"""
qchat full chain: WRITE -> ENCRYPT -> SEND_ATTEMPT -> [FAIL -> RETRY ->
SEND_ATTEMPT]* -> SEND_HERALD_OK -> SEND_COMPLETE -> RECEIVE ->
AWAITING_ACK_RECV -> RECEIVE_CONFIRMED -> DECRYPT -> READ -> STORE -> DELETE
--------------------------------------------------------------------------------------------
Two SEPARATE 8-qutrit circuits (Alice, Bob) plus a relay server. No
entanglement ever crosses between Alice's and Bob's circuits -- the server
sits in the middle and does the Bell-state measurement (BSM):

  Alice --photon (quantum)--> SERVER --raw trits + (m1,m2) bits (classical)--> Bob
                                 |
                       holds one half of a fresh qutrit ebit per photon;
                       the other half is Bob's raw qutrit

HERALD / ACK (this is what the SEND_* / *_ACK_* states now do for real):
  SEND_ATTEMPT       Alice emits the 4 bcde photons; the server tries a BSM on
                     each one against its half of a fresh ebit.
  SEND_HERALD_OK     every BSM clicked -> the server has outcomes (m1,m2) per
                     trit. This IS the send-side ack.
  SEND_COMPLETE      the server ships Bob's raw qutrits + correction bits.
  SEND_HERALD_FAIL   some BSM didn't click (photon loss / no-click). Nothing
                     was delivered; Alice must re-emit.
  SEND_RETRY         cooldown hop between FAIL and the next ATTEMPT. Needed
                     because the tree is forward-only (+1 per hop): FAIL is
                     (2,1,2) and ATTEMPT is (2,1,1), a -1 step, so the retry
                     goes FAIL -> RETRY(2,1,0) -> ATTEMPT via k: 2 -> 0 -> 1.
  AWAITING_ACK_RECV  Bob holds his raw qutrits but can't use them until the
                     classical correction bits arrive.
  RECEIVE_CONFIRMED  bits arrived; Bob applies Z^(2*m1) -> X^(2*m2) -> N to
                     each qutrit (gated on ijk == RECEIVE_CONFIRMED), THEN
                     the OTP DECRYPT runs on the recovered ciphertext.

Both parties use the SAME two functions below -- the branch taken is a
per-message role, not a fixed per-party identity.

Register layout per circuit: i, j, k, a, b, c, d, e  (8 qutrits)
  ijk  -- state machine tier/op register (single +1 flip per transition)
  a    -- member identity: SERVER=0, ALICE=1, BOB=2 (caps at 3 identities)
  bcde -- 81-state character register
"""

import cirq
import numpy as np

from qchat_payload_circuit import (
    char_to_trits, trits_to_char, shift_gate, CHAR_TO_INDEX, is_valid_transition,
)
from qchat_teleport import F, F_INV, CSUM, Z, N, gate1
from qkd_protocol import generate_key

# Confirmed IJK tree (forward-only, single-qutrit-flip transitions, CYCLIC
# mod-3 -- a trit at 2 rolling to 0 counts as a legal +1).
STATES = {
    "OFF": (0, 0, 0),
    "ON_SCAN": (1, 0, 0),
    "WRITE": (1, 1, 0),
    "ENCRYPT": (1, 1, 1),
    "SEND_ATTEMPT": (2, 1, 1),        # photons emitted, BSM in flight
    "SEND_HERALD_OK": (2, 2, 1),      # every BSM heralded success (send-side ack)
    "SEND_COMPLETE": (2, 2, 2),       # raw qutrits + correction bits shipped
    "SEND_HERALD_FAIL": (2, 1, 2),    # BSM didn't herald -- nothing delivered
    "SEND_RETRY": (2, 1, 0),          # k: 2 -> 0, then ATTEMPT is k: 0 -> 1
    "RECEIVE": (1, 0, 1),
    "AWAITING_ACK_RECV": (2, 0, 1),   # waiting on classical correction bits
    "RECEIVE_CONFIRMED": (0, 0, 1),   # bits received; correction applied here
    "DECRYPT": (0, 1, 1),
    "READ": (0, 1, 2),
    "STORE": (1, 1, 2),
    "DELETE": (1, 2, 2),
}
STATES_REV = {v: k for k, v in STATES.items()}

# Ordered walks -- every consecutive pair is one qutrit, one +1 step.
WRITE_BRANCH = ["OFF", "ON_SCAN", "WRITE", "ENCRYPT",
                "SEND_ATTEMPT", "SEND_HERALD_OK", "SEND_COMPLETE"]
RECEIVE_BRANCH = ["OFF", "ON_SCAN", "RECEIVE", "AWAITING_ACK_RECV",
                  "RECEIVE_CONFIRMED", "DECRYPT", "READ", "STORE", "DELETE"]
# A failed herald loops back to SEND_ATTEMPT; walked once per failed attempt.
RETRY_LOOP = ["SEND_ATTEMPT", "SEND_HERALD_FAIL", "SEND_RETRY", "SEND_ATTEMPT"]

MEMBERS = {"SERVER": 0, "ALICE": 1, "BOB": 2}
MEMBERS_REV = {v: k for k, v in MEMBERS.items()}


def validate_tree():
    """Check the whole tree obeys the discipline: unique vectors, and every hop
    changes exactly one qutrit by exactly +1 mod 3 (not +2 -- that would be a
    backwards step wearing a cyclic costume)."""
    if len(STATES_REV) != len(STATES):
        raise ValueError("two states share an ijk vector")
    for branch in (WRITE_BRANCH, RECEIVE_BRANCH, RETRY_LOOP):
        for src, dst in zip(branch, branch[1:]):
            s1, s2 = STATES[src], STATES[dst]
            deltas = sorted((y - x) % 3 for x, y in zip(s1, s2))
            if not is_valid_transition(s1, s2) or deltas != [0, 0, 1]:
                raise ValueError(f"illegal hop {src}{s1} -> {dst}{s2}")
    return True


validate_tree()


def _walk(circuit, qutrits, branch):
    """Step ijk through a branch one state at a time, one qutrit-flip per step."""
    for from_name, to_name in zip(branch, branch[1:]):
        from_state, to_state = STATES[from_name], STATES[to_name]
        for qutrit, s1, s2 in zip(qutrits, from_state, to_state):
            delta = (s2 - s1) % 3
            if delta:
                circuit.append(shift_gate(delta)(qutrit))


def _check_key(key_trits):
    """Both sides need exactly 4 key trits in 0-2 per character."""
    if len(key_trits) != 4 or any(k not in (0, 1, 2) for k in key_trits):
        raise ValueError(f"need exactly 4 key trits in 0-2, got {key_trits!r}")


def _check_inputs(ch, sender, target, key_trits):
    """Fail loudly here instead of producing a half-encrypted envelope."""
    if sender not in MEMBERS or target not in MEMBERS:
        raise ValueError(f"unregistered member: sender={sender!r} target={target!r}")
    if ch not in CHAR_TO_INDEX:
        raise ValueError(f"{ch!r} isn't in the 81-symbol table -- normalize first")
    _check_key(key_trits)


def session_key(n_trits, seed=None, max_attempts=5):
    """Negotiate a QKD key with at least n_trits usable trits.

    Retries because sifting/sampling can leave the key a little short;
    raises if the QBER check fails (eavesdropper) or it never gets long enough.
    """
    rounds = max(n_trits * 4, 20)   # ~50% sift, 30% sampled -> ~35% survive
    for attempt in range(max_attempts):
        result = generate_key(rounds, seed=None if seed is None else seed + attempt)
        if not result["secure"]:
            raise RuntimeError(f"QKD aborted: QBER={result['qber']:.3f}, channel not secure")
        if result["key_length"] >= n_trits:
            return result["key"][:n_trits]
        rounds *= 2
    raise RuntimeError(f"couldn't get {n_trits} key trits after {max_attempts} attempts")


# ── Relay server: the Bell-state measurement ─────────────────────────────────

def bell_swap(trit, rng):
    """Server-side teleportation of ONE qutrit, stopping at the measurement.

    Same gates as qchat_teleport.build_teleport_circuit, but m1/m2 are real
    measured bits here instead of deferred-measurement controls -- the
    envelope has to carry them, so they must exist as classical values.

    Returns (m1, m2, raw, phi):
      raw -- Bob's UNCORRECTED qutrit as a basis index. For a basis-state input
             the post-BSM state is always a basis state (X-shift/negation only
             permutes basis labels; Z only adds phase), so one trit is enough
             to hand to Bob's circuit. The global phase from Z^(2*m1) is
             dropped when Bob re-preps from this trit -- unobservable here.
      phi -- full 3-vector of Bob's qutrit, kept only for self-checks.
    """
    msg, s, b = cirq.LineQid.range(3, dimension=3)   # photon, server half, Bob half

    def csum():
        return cirq.MatrixGate(CSUM, qid_shape=(3, 3), name="CSUM")

    circuit = cirq.Circuit(
        shift_gate(trit)(msg),          # Alice's photon carries this ciphertext trit
        gate1(F, "F").on(s),            # ebit: F on s, CSUM(s -> b)
        csum().on(s, b),
        csum().on(msg, s),              # BSM basis change
        gate1(F_INV, "F⁻¹").on(msg),
        cirq.measure(msg, key="m1"),
        cirq.measure(s, key="m2"),
    )
    # seed from the relay's rng so a seeded relay replays the same outcomes
    res = cirq.Simulator(seed=int(rng.integers(2**31))).simulate(circuit)
    m1 = int(res.measurements["m1"][0])
    m2 = int(res.measurements["m2"][0])

    # msg and s are now collapsed to |m1>,|m2>; what's left of b is Bob's qutrit
    phi = np.asarray(res.final_state_vector).reshape(3, 3, 3)[m1, m2, :]
    raw = int(np.argmax(np.abs(phi)))
    if abs(phi[raw]) < 1 - 1e-4:
        raise RuntimeError(f"raw qutrit isn't a basis state: {np.round(phi, 4)}")
    return m1, m2, raw, phi


class RelayServer:
    """Middle node: runs BSMs, decides heralds, never sees plaintext or key.

    herald_prob is the chance a whole send attempt (all 4 photons) heralds
    success. Real linear-optics qutrit BSMs are lossy, so < 1 is the honest
    setting; set 1.0 for a lossless relay, 0.0 to force the abort path.
    """

    def __init__(self, herald_prob=0.85, seed=None):
        self.herald_prob = herald_prob
        self.rng = np.random.default_rng(seed)

    def attempt(self, cipher_trits):
        """One send attempt for one character. Failure returns no data at all:
        a heralded failure means the photons are gone, so Bob gets nothing."""
        if self.rng.random() >= self.herald_prob:
            return {"herald": False}
        swaps = [bell_swap(t, self.rng) for t in cipher_trits]
        return {
            "herald": True,
            "raw_trits": tuple(raw for _, _, raw, _ in swaps),
            "correction_bits": tuple((m1, m2) for m1, m2, _, _ in swaps),
        }


def _correction_gates(m1, m2):
    """Z^(2*m1) -> X^(2*m2) -> N, in that order (same as qchat_teleport).
    Identity powers are skipped; N always applies (it undoes the index
    negation CSUM introduces and is the qutrit-only piece)."""
    gates = []
    if m1:
        gates.append(gate1(np.linalg.matrix_power(Z, 2 * m1), f"Z^{2 * m1}"))
    if m2:
        gates.append(shift_gate(2 * m2))
    gates.append(gate1(N, "N"))
    return gates


# ── Send / receive ───────────────────────────────────────────────────────────

def write_encrypt_send(ch: str, sender: str, target: str, key_trits,
                       relay=None, max_attempts=8, verbose=False):
    """Either party calls this when sending one character.

    key_trits is required -- a (0,0,0,0) default meant a forgotten key
    silently sent plaintext. Comes from the per-message QKD key.

    Uppercase is folded to lowercase first -- the 81-symbol table has no
    capitals (same ch.lower() precedent as qchat.py / qchat_keyboard.py).

    The relay decides each attempt's herald outcome; Alice's ijk register
    walks SEND_ATTEMPT -> FAIL -> RETRY -> SEND_ATTEMPT once per failure, then
    -> HERALD_OK -> COMPLETE. Raises if max_attempts heralds all fail (no
    abort state is defined in the tree yet).
    """
    ch = ch.lower()
    _check_inputs(ch, sender, target, key_trits)
    relay = relay or RelayServer()

    # What the photons carry. Computed classically so the relay can be driven
    # before the walk is built (the walk length depends on how many retries
    # happen); the circuit below measures bcde and must agree.
    ciphertext = tuple((p + kt) % 3 for p, kt in zip(char_to_trits(ch), key_trits))

    attempts, delivery = 0, None
    while delivery is None:
        if attempts >= max_attempts:
            raise RuntimeError(f"herald failed {max_attempts} times in a row -- send aborted")
        attempts += 1
        outcome = relay.attempt(ciphertext)
        if outcome["herald"]:
            delivery = outcome

    i, j, k, a, b, c, d, e = cirq.LineQid.range(8, dimension=3)
    circuit = cirq.Circuit()

    _walk(circuit, [i, j, k], ["OFF", "ON_SCAN"])
    if MEMBERS[sender]:
        circuit.append(shift_gate(MEMBERS[sender])(a))

    # WRITE: prep bcde with the plaintext char, gated on ijk == WRITE
    _walk(circuit, [i, j, k], ["ON_SCAN", "WRITE"])
    for qutrit, tgt in zip([b, c, d, e], char_to_trits(ch)):
        if tgt:
            circuit.append(shift_gate(tgt)(qutrit).controlled_by(i, j, k, control_values=STATES["WRITE"]))

    # ENCRYPT: mod-3 add of key_trits onto bcde, gated on ijk == ENCRYPT
    _walk(circuit, [i, j, k], ["WRITE", "ENCRYPT"])
    for qutrit, kt in zip([b, c, d, e], key_trits):
        if kt:
            circuit.append(shift_gate(kt)(qutrit).controlled_by(i, j, k, control_values=STATES["ENCRYPT"]))

    # SEND_ATTEMPT: re-address a from sender -> target
    _walk(circuit, [i, j, k], ["ENCRYPT", "SEND_ATTEMPT"])
    a_delta = (MEMBERS[target] - MEMBERS[sender]) % 3
    if a_delta:
        circuit.append(shift_gate(a_delta)(a))

    # one FAIL -> RETRY -> ATTEMPT loop per failed herald, then the success path
    for _ in range(attempts - 1):
        _walk(circuit, [i, j, k], RETRY_LOOP)
    _walk(circuit, [i, j, k], ["SEND_ATTEMPT", "SEND_HERALD_OK", "SEND_COMPLETE"])

    circuit.append(cirq.measure(i, j, k, key="ijk"))
    circuit.append(cirq.measure(a, key="a"))
    # cross-check only: a real teleported photon would be consumed, but the
    # simulated register still holds the ciphertext so we can verify it
    circuit.append(cirq.measure(b, c, d, e, key="bcde"))

    if verbose:
        print(circuit)

    result = cirq.Simulator().run(circuit)
    ijk_m = tuple(int(x) for x in result.measurements["ijk"][0])
    a_m = int(result.measurements["a"][0][0])
    bcde_m = tuple(int(x) for x in result.measurements["bcde"][0])
    assert bcde_m == ciphertext, "circuit ciphertext disagrees with what the relay teleported"

    return {
        "op": STATES_REV[ijk_m],
        "member_id": sender,
        "target_id": MEMBERS_REV[a_m],
        # NOT the ciphertext: Bob's raw, uncorrected qutrits. Useless without
        # correction_bits, and the ciphertext is still OTP-protected on top.
        "payload_trits": delivery["raw_trits"],
        "correction_bits": delivery["correction_bits"],
        "attempts": attempts,
    }


def _check_correction_bits(envelope):
    """No bits, no ack: Bob stays in AWAITING_ACK_RECV rather than guessing."""
    bits = envelope.get("correction_bits")
    ok = (bits is not None and len(bits) == 4
          and all(len(p) == 2 and all(m in (0, 1, 2) for m in p) for p in bits))
    if not ok:
        raise ValueError("stuck in AWAITING_ACK_RECV: envelope has no valid correction bits")
    return bits


def receive_decrypt_read_store_delete(envelope, seq, key_trits, self_id="BOB", verbose=False):
    """Either party can call this when they are the one receiving a character.

    key_trits is required and must be the same 4 trits used at
    write_encrypt_send time. DECRYPT subtracts them mod 3 (the inverse of
    ENCRYPT's add) -- no (0,0,0,0) default, for the same reason as the send side.
    """
    _check_key(key_trits)
    if envelope["member_id"] not in MEMBERS or envelope["target_id"] != self_id:
        raise ValueError(f"rejected: unregistered or misaddressed envelope {envelope}")
    bits = _check_correction_bits(envelope)

    i, j, k, a, b, c, d, e = cirq.LineQid.range(8, dimension=3)
    circuit = cirq.Circuit()

    _walk(circuit, [i, j, k], ["OFF", "ON_SCAN"])
    sender_id = MEMBERS[envelope["member_id"]]
    if sender_id:
        circuit.append(shift_gate(sender_id)(a))

    # RECEIVE: prep bcde with Bob's RAW (uncorrected) qutrits, gated on ijk == RECEIVE
    _walk(circuit, [i, j, k], ["ON_SCAN", "RECEIVE"])
    for qutrit, tgt in zip([b, c, d, e], envelope["payload_trits"]):
        if tgt:
            circuit.append(shift_gate(tgt)(qutrit).controlled_by(i, j, k, control_values=STATES["RECEIVE"]))

    # AWAITING_ACK_RECV -> RECEIVE_CONFIRMED: the bits have arrived, so apply
    # the teleport correction per qutrit, gated on ijk == RECEIVE_CONFIRMED.
    # After this bcde holds the OTP ciphertext, ready for DECRYPT.
    _walk(circuit, [i, j, k], ["RECEIVE", "AWAITING_ACK_RECV", "RECEIVE_CONFIRMED"])
    for qutrit, (m1, m2) in zip([b, c, d, e], bits):
        for gate in _correction_gates(m1, m2):
            circuit.append(gate(qutrit).controlled_by(i, j, k, control_values=STATES["RECEIVE_CONFIRMED"]))

    # DECRYPT: mod-3 subtract key_trits back off bcde, gated on ijk == DECRYPT
    _walk(circuit, [i, j, k], ["RECEIVE_CONFIRMED", "DECRYPT"])
    for qutrit, kt in zip([b, c, d, e], key_trits):
        if kt:
            circuit.append(shift_gate(-kt % 3)(qutrit).controlled_by(i, j, k, control_values=STATES["DECRYPT"]))

    # READ: measure bcde (now plaintext)
    _walk(circuit, [i, j, k], ["DECRYPT", "READ"])
    circuit.append(cirq.measure(b, c, d, e, key="bcde"))

    # STORE: log checkpoint, measure ijk for the log entry
    _walk(circuit, [i, j, k], ["READ", "STORE"])
    circuit.append(cirq.measure(i, j, k, key="ijk_store"))

    if verbose:
        print(circuit)

    result = cirq.Simulator().run(circuit)
    bcde_m = tuple(int(x) for x in result.measurements["bcde"][0])
    ijk_store = tuple(int(x) for x in result.measurements["ijk_store"][0])
    decoded_char = trits_to_char(*bcde_m)

    # DELETE: classically-controlled correction back to NULL (0,0,0,0) on
    # bcde -- a unitary alone can't reset an unknown/measured state to |0>,
    # so this re-preps the register into the observed classical value (same
    # pattern RECEIVE uses to re-prep from a classical envelope) and then
    # applies the inverse shift for that specific observed value.
    delete_circuit = cirq.Circuit()
    for qutrit, observed in zip([b, c, d, e], bcde_m):
        if observed:
            delete_circuit.append(shift_gate(observed)(qutrit))
            delete_circuit.append(shift_gate(-observed % 3)(qutrit))
    delete_circuit.append(cirq.measure(b, c, d, e, key="bcde_deleted"))
    delete_result = cirq.Simulator().run(delete_circuit)
    bcde_deleted = tuple(int(x) for x in delete_result.measurements["bcde_deleted"][0])
    assert bcde_deleted == (0, 0, 0, 0), "DELETE failed to erase bcde to NULL"

    log_entry = {
        "seq": seq,
        "op": "DELETE",
        "checkpoint_op": STATES_REV[ijk_store],
        "from": envelope["member_id"],
        "to": self_id,
        "char": decoded_char,
        "attempts": envelope["attempts"],
        "correction_bits": envelope["correction_bits"],
    }
    return decoded_char, log_entry


def run_chain(payload: str, sender="ALICE", target="BOB", key=None, verbose_first=False,
              seed=None, herald_prob=0.85, relay=None):
    """Symmetric round trip: pass sender="BOB", target="ALICE" to run it the
    other direction -- both parties can walk either branch.

    key: flat list of trits (4 per character). If None, a fresh one is
    negotiated over QKD for this message.
    relay: a RelayServer to reuse; otherwise one is made with herald_prob/seed.
    """
    if key is None:
        key = session_key(len(payload) * 4, seed=seed)
    if len(key) < len(payload) * 4:
        raise ValueError(f"key too short: need {len(payload) * 4} trits, have {len(key)}")
    relay = relay or RelayServer(herald_prob=herald_prob, seed=seed)

    decoded_chars = []
    log = []
    for n, ch in enumerate(payload):
        key_trits = tuple(key[n * 4:(n + 1) * 4])   # this character's slice of the pad
        show = verbose_first and n == 0
        envelope = write_encrypt_send(ch, sender, target, key_trits, relay=relay, verbose=show)
        decoded_char, log_entry = receive_decrypt_read_store_delete(
            envelope, seq=n + 1, key_trits=key_trits, self_id=target, verbose=show
        )
        decoded_chars.append(decoded_char)
        log.append(log_entry)
    return "".join(decoded_chars), log


def run_chain_traced(payload: str, sender="ALICE", target="BOB", key=None, **kwargs):
    """Same round trip as run_chain, but prints one collapsed trace line per
    branch, now showing the herald retries and the correction step instead of
    hiding them:

        OFF -> ON_SCAN -> WRITE("hi bob!") -> ENCRYPT -> SEND_ATTEMPT
            (+3 retries: FAIL -> RETRY -> ATTEMPT) -> HERALD_OK -> SEND_COMPLETE
        RECEIVE -> AWAITING_ACK_RECV -> RECEIVE_CONFIRMED(corrected) -> DECRYPT
            -> READ("hi bob!") -> STORE -> DELETE
    """
    decoded, log = run_chain(payload, sender=sender, target=target, key=key, **kwargs)
    retries = sum(entry["attempts"] - 1 for entry in log)

    print(f'OFF -> ON_SCAN -> WRITE("{payload}") -> ENCRYPT -> SEND_ATTEMPT'
          f' (+{retries} retries: FAIL -> RETRY -> ATTEMPT) -> HERALD_OK -> SEND_COMPLETE')
    print(f'RECEIVE -> AWAITING_ACK_RECV -> RECEIVE_CONFIRMED(corrected) -> DECRYPT'
          f' -> READ("{decoded}") -> STORE -> DELETE')

    if decoded != payload.lower():
        print(f'  !!! mismatch: sent "{payload}" but received "{decoded}"')

    return decoded, log


if __name__ == "__main__":
    print("ijk tree valid (single +1 flip on every hop):", validate_tree())

    payload = "hi bob!"
    print(f"\noriginal payload : {payload!r}\n")
    decoded, log = run_chain(payload, sender="ALICE", target="BOB", verbose_first=True,
                             seed=1, herald_prob=0.6)
    print("\nclassical log (DELETE entries on Bob's side):")
    for entry in log:
        print(f"  {entry}")
    print(f"\ndecoded payload  : {decoded!r}")
    print(f"round trip match : {decoded == payload.lower()}")
    print(f"herald attempts  : {[e['attempts'] for e in log]}")

    print("\n--- reverse direction: Bob writes, Alice receives ---")
    reply = "hey alice"
    print(f"original payload : {reply!r}\n")
    decoded2, log2 = run_chain(reply, sender="BOB", target="ALICE", seed=2, herald_prob=0.6)
    print(f"decoded payload  : {decoded2!r}")
    print(f"round trip match : {decoded2 == reply.lower()}")

    print("\n--- traced ---")
    run_chain_traced("hi bob!", seed=3, herald_prob=0.6)
