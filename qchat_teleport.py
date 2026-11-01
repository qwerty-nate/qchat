"""
QChat - Qutrit Teleportation Protocol (Cirq, with noisy entangled pair)
Nate Warner - 2026

LOGIC OVERVIEW:
─────────────────────────────────────────────────────────────────────────────
Teleport a qutrit |ψ> from Grid A (sender) to Grid B (receiver) through a
pre-shared entangled pair, then measure how well it survives when that pair
is damaged by noise.

Qutrits (Cirq LineQid, dimension=3):
  msg  — Grid A's message qutrit |ψ>
  a    — Grid A's half of the ebit
  b    — Grid B's half of the ebit

  1. ENTANGLEMENT LAYER: F on a, then CSUM(a -> b) gives
     |Φ+> = (1/√3)(|00> + |11> + |22>)
  2. NOISE: qutrit depolarizing channel D3(p) on the ebit halves.
     This models the pair degrading while it is distributed or stored.
  3. QUANTUM LAYER: Bell measurement, CSUM(msg -> a), then F_inv on msg.
     m1 = msg readout, m2 = a readout
  4. CLASSICAL LAYER: the receiver applies Z^(2·m1) -> X^(2·m2) -> N.
     N (|n> -> |-n mod 3>) undoes the index negation CSUM introduces.
     It is invisible for qubits and required for qutrits.

DEFERRED MEASUREMENT:
  The corrections are applied as gates controlled by msg and a, not as
  classically controlled gates after a measurement. The two are equivalent
  (principle of deferred measurement). Doing it this way means one
  density-matrix simulation averages over all 9 outcomes (m1, m2) exactly,
  with no shot noise.

BENCHMARK:
  Without entanglement (measure-and-prepare), the best average fidelity
  for a d-level state is 2/(d+1) = 0.5 for qutrits. Beating 0.5 means the
  noisy pair is still doing quantum work.

REPLACES the earlier Gell-Mann rotation version of this file, which never
used the ebit and gave fidelity as low as ~0.03 on non-trivial outcomes.
─────────────────────────────────────────────────────────────────────────────
"""

import csv
import numpy as np
import cirq

# ── Qutrit operators ───────────────────────────────────────────────────────────
W = np.exp(2j * np.pi / 3)                                   # cube root of unity
X = np.roll(np.eye(3), 1, axis=0).astype(complex)            # |k> -> |k+1 mod 3>
Z = np.diag([1, W, W**2])                                    # |k> -> ω^k |k>
F = np.array([[W**(r*c) for c in range(3)] for r in range(3)]) / np.sqrt(3)  # qutrit Fourier
F_INV = F.conj().T
N = np.zeros((3, 3), dtype=complex)                          # |n> -> |-n mod 3>
for n in range(3):
    N[(-n) % 3, n] = 1

CSUM = np.zeros((9, 9), dtype=complex)                       # |c,t> -> |c, t+c mod 3>
for c in range(3):
    for t in range(3):
        CSUM[c*3 + (t + c) % 3, c*3 + t] = 1

CLASSICAL_LIMIT = 2 / (3 + 1)   # 0.5, best fidelity without entanglement


def gate1(U, name):
    """Wrap a 3x3 unitary as a one-qutrit Cirq gate (named so circuit diagrams read well)."""
    return cirq.MatrixGate(U, qid_shape=(3,), name=name)


def controlled_power(U, name):
    """Two-qutrit gate |m><m| ⊗ U^m. This is how 'apply U^m if the readout was m'
    becomes a quantum-controlled gate under deferred measurement."""
    M = np.zeros((9, 9), dtype=complex)
    for m in range(3):
        M[m*3:m*3+3, m*3:m*3+3] = np.linalg.matrix_power(U, m)
    return cirq.MatrixGate(M, qid_shape=(3, 3), name=name)


# ── Noise channel ──────────────────────────────────────────────────────────────

class QutritDepolarize(cirq.Gate):
    """ρ -> (1-p)ρ + p·I/3. Written as a mix of the 9 X^a Z^b operators so Cirq
    treats it like its built-in qubit channels."""

    def __init__(self, p):
        self.p = p

    def _qid_shape_(self):
        return (3,)

    def _mixture_(self):
        ops = [np.linalg.matrix_power(X, a) @ np.linalg.matrix_power(Z, b)
               for a in range(3) for b in range(3)]
        probs = [1 - self.p + self.p/9] + [self.p/9] * 8   # identity keeps the leftover weight
        return list(zip(probs, ops))

    def _circuit_diagram_info_(self, args):
        return f"D3({self.p:.2f})"


# ── Circuit ────────────────────────────────────────────────────────────────────

def build_teleport_circuit(p=0.0, noisy_legs=("a", "b")):
    """Full teleport circuit. p sets the depolarizing strength on each ebit half
    listed in noisy_legs: ("a", "b") = both halves, ("b",) = only the half sent to Grid B."""
    msg, a, b = cirq.LineQid.range(3, dimension=3)
    circuit = cirq.Circuit()

    # 1. Ebit: F on a, then CSUM(a -> b)
    circuit.append(gate1(F, "F").on(a))
    circuit.append(cirq.MatrixGate(CSUM, qid_shape=(3, 3), name="CSUM").on(a, b))

    # 2. Noise on the shared pair. Skipped at p=0 so the ideal circuit stays clean.
    if p > 0:
        legs = {"a": a, "b": b}
        circuit.append(QutritDepolarize(p).on(legs[k]) for k in noisy_legs)

    # 3. Bell measurement basis change on Grid A
    circuit.append(cirq.MatrixGate(CSUM, qid_shape=(3, 3), name="CSUM").on(msg, a))
    circuit.append(gate1(F_INV, "F⁻¹").on(msg))

    # 4. Corrections on Grid B: Z^(2·m1), then X^(2·m2), then N
    circuit.append(controlled_power(np.linalg.matrix_power(Z, 2), "Z²^m1").on(msg, b))
    circuit.append(controlled_power(np.linalg.matrix_power(X, 2), "X²^m2").on(a, b))
    circuit.append(gate1(N, "N").on(b))
    return circuit


def receiver_state(psi, circuit):
    """Run the circuit with msg = |ψ> and return Grid B's 3x3 density matrix."""
    initial = np.kron(psi, np.kron([1, 0, 0], [1, 0, 0])).astype(np.complex64)
    rho = cirq.DensityMatrixSimulator().simulate(circuit, initial_state=initial).final_density_matrix
    return cirq.partial_trace(rho.reshape([3] * 6), [2])     # keep qutrit index 2 = b


def teleport_fidelity(psi, circuit):
    """Fidelity between the ideal |ψ> and what Grid B actually holds."""
    rho_b = receiver_state(psi, circuit)
    return float(cirq.fidelity(rho_b, psi.astype(np.complex64), qid_shape=(3,)))


# ── Test states ────────────────────────────────────────────────────────────────

def mub_states():
    """The 12 states from qutrit mutually unbiased bases (4 bases x 3 states).
    Why these: they form a 2-design, so their average fidelity equals the
    average over ALL qutrit states exactly. 12 runs instead of thousands of random ones."""
    states = [np.eye(3, dtype=complex)[j] for j in range(3)]   # computational basis
    for k in range(3):
        for j in range(3):
            v = np.array([W**(k*n*n + j*n) for n in range(3)]) / np.sqrt(3)
            states.append(v)
    return states


def create_message(alpha, beta, gamma):
    """|ψ> = α|0> + β|1> + γ|2>, normalized."""
    v = np.array([alpha, beta, gamma], dtype=complex)
    return v / np.linalg.norm(v)


# ── Metrics ────────────────────────────────────────────────────────────────────

def average_fidelity(p, noisy_legs=("a", "b")):
    """Average teleportation fidelity at noise p, plus the textbook prediction as a check."""
    circuit = build_teleport_circuit(p, noisy_legs)
    fids = [teleport_fidelity(psi, circuit) for psi in mub_states()]
    # Theory: each depolarized half keeps the ebit with weight (1-p).
    # Entanglement fidelity F_e = s + (1-s)/9 with s = (1-p)^k, and F_avg = (3·F_e + 1)/4
    s = (1 - p) ** len(noisy_legs)
    theory = (3 * (s + (1 - s) / 9) + 1) / 4
    return {
        "p": round(p, 4),
        "legs": "+".join(noisy_legs),
        "avg_fidelity": float(np.mean(fids)),
        "min_fidelity": float(np.min(fids)),
        "theory": theory,
        "beats_classical": float(np.mean(fids)) > CLASSICAL_LIMIT,
    }


def noise_sweep(p_values, noisy_legs=("a", "b")):
    """Average fidelity across a range of noise strengths."""
    return [average_fidelity(p, noisy_legs) for p in p_values]


def classical_crossover(rows):
    """First noise level where teleportation no longer beats 0.5 (None if it always does)."""
    for r in rows:
        if not r["beats_classical"]:
            return r["p"]
    return None


def save_csv(rows, path):
    """Write sweep rows to CSV for plotting / the paper."""
    with open(path, "w", newline="") as f:
        w = csv.DictWriter(f, fieldnames=rows[0].keys())
        w.writeheader()
        w.writerows(rows)


# ── Backward-compatible entry point (used by qchat_keyboard.py) ───────────────

def rho_to_ket(rho, reference):
    """Closest pure state to rho (its top eigenvector), with global phase lined
    up to `reference` so element-wise comparisons in the decoder still work.
    Exact when rho is pure (p=0); an approximation once noise mixes it."""
    vals, vecs = np.linalg.eigh(rho)
    ket = vecs[:, np.argmax(vals)].astype(complex)
    overlap = np.vdot(ket, reference)
    if abs(overlap) > 1e-12:
        ket *= overlap / abs(overlap)        # strip the arbitrary eigenvector phase
    return ket


def teleport(message_state, verbose=True, p=0.0):
    """Teleport one qutrit. Returns (Grid B state vector, fidelity).

    Returns a 3-vector, not the density matrix, because qchat_keyboard.py and
    qchat_decoder.py compare recovered states with |<a|b>|^2 on kets. Use
    receiver_state() directly if you want the full (possibly mixed) rho.
    p=0 is the ideal channel, so fidelity should be 1."""
    message_state = np.asarray(message_state, dtype=complex)
    circuit = build_teleport_circuit(p)
    rho_b = receiver_state(message_state, circuit)
    fid = float(cirq.fidelity(rho_b, message_state.astype(np.complex64), qid_shape=(3,)))
    if verbose:
        print(f"  |ψ> = {np.round(message_state, 3)}  p = {p}  fidelity = {fid:.6f}")
    return rho_to_ket(rho_b, message_state), fid


# ── Run ────────────────────────────────────────────────────────────────────────

if __name__ == "__main__":
    print("QChat — Qutrit Teleportation with a Noisy Ebit\n")

    print("Circuit (p = 0.1, both halves noisy):")
    print(build_teleport_circuit(0.1))

    # Sanity check: the ideal channel should be perfect for every test state
    ideal = average_fidelity(0.0)
    print(f"\nIdeal channel: avg fidelity = {ideal['avg_fidelity']:.6f}, min = {ideal['min_fidelity']:.6f}")

    p_values = np.round(np.linspace(0, 1, 21), 2)
    for legs in [("a", "b"), ("b",)]:
        rows = noise_sweep(p_values, legs)
        print(f"\nNoise on ebit half/halves: {'+'.join(legs)}")
        print(f"  {'p':>5} {'F_avg':>9} {'theory':>9}  > 0.5?")
        for r in rows:
            print(f"  {r['p']:>5.2f} {r['avg_fidelity']:>9.4f} {r['theory']:>9.4f}  {'yes' if r['beats_classical'] else 'no'}")
        print(f"  Drops to the classical limit at p ≈ {classical_crossover(rows)}")
        save_csv(rows, f"teleport_noise_{'_'.join(legs)}.csv")
