"""
Gell-Mann matrices -- the 8 generators of SU(3), plus qutrit basis kets.
Imported by qchat_keyboard.py and qchat_decoder.py.

These play the role for qutrits that the Pauli matrices play for qubits:
  λ1, λ4, λ6  -- symmetric (X-like) in the |0>/|1>, |0>/|2>, |1>/|2> subspaces
  λ2, λ5, λ7  -- antisymmetric (Y-like) in those same subspaces
  λ3, λ8      -- diagonal (Z-like); λ8 is the "hypercharge" generator
Standard normalization: Tr(λa λb) = 2 δab.
"""

import numpy as np

# ── Off-diagonal generators ───────────────────────────────────────────────────
lambda_1 = np.array([[0, 1, 0],
                     [1, 0, 0],
                     [0, 0, 0]], dtype=complex)

lambda_2 = np.array([[0, -1j, 0],
                     [1j, 0, 0],
                     [0, 0, 0]], dtype=complex)

lambda_4 = np.array([[0, 0, 1],
                     [0, 0, 0],
                     [1, 0, 0]], dtype=complex)

lambda_5 = np.array([[0, 0, -1j],
                     [0, 0, 0],
                     [1j, 0, 0]], dtype=complex)

lambda_6 = np.array([[0, 0, 0],
                     [0, 0, 1],
                     [0, 1, 0]], dtype=complex)

lambda_7 = np.array([[0, 0, 0],
                     [0, 0, -1j],
                     [0, 1j, 0]], dtype=complex)

# ── Diagonal generators ───────────────────────────────────────────────────────
lambda_3 = np.array([[1, 0, 0],
                     [0, -1, 0],
                     [0, 0, 0]], dtype=complex)

lambda_8 = np.array([[1, 0, 0],
                     [0, 1, 0],
                     [0, 0, -2]], dtype=complex) / np.sqrt(3)

GELL_MANN = {
    1: lambda_1, 2: lambda_2, 3: lambda_3, 4: lambda_4,
    5: lambda_5, 6: lambda_6, 7: lambda_7, 8: lambda_8,
}

# ── Qutrit basis kets ─────────────────────────────────────────────────────────
ket_0 = np.array([1, 0, 0], dtype=complex)
ket_1 = np.array([0, 1, 0], dtype=complex)
ket_2 = np.array([0, 0, 1], dtype=complex)


def normalize(state):
    """Scale a state vector to unit length (leave a zero vector alone rather than divide by 0)."""
    state = np.asarray(state, dtype=complex)
    norm = np.linalg.norm(state)
    return state / norm if norm > 0 else state


def check_algebra():
    """Sanity check: Hermitian, traceless, and Tr(λa λb) = 2δab for all 8."""
    for a, la in GELL_MANN.items():
        assert np.allclose(la, la.conj().T), f"λ{a} not Hermitian"
        assert abs(np.trace(la)) < 1e-12, f"λ{a} not traceless"
        for b, lb in GELL_MANN.items():
            expected = 2.0 if a == b else 0.0
            assert abs(np.trace(la @ lb) - expected) < 1e-12, f"Tr(λ{a}λ{b}) wrong"
    return True


if __name__ == "__main__":
    print("Gell-Mann algebra OK:", check_algebra())
