def c_to_f(celsius):
    return celsius * 9 / 5 + 32


def test_boiling_point():
    assert c_to_f(100) == 211  # wrong on purpose: the demo shows the AI explaining this failure
