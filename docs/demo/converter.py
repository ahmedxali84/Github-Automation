"""Convert temperatures between Celsius, Fahrenheit and Kelvin."""
import sys


def c_to_f(celsius):
    return celsius * 9 / 5 + 32


def f_to_c(fahrenheit):
    return (fahrenheit - 32) * 5 / 9


def c_to_k(celsius):
    return celsius + 273.15


def main(argv):
    value, unit = float(argv[0]), argv[1].upper()
    if unit == "C":
        print(f"{value} °C = {c_to_f(value):.1f} °F = {c_to_k(value):.2f} K")
    else:
        print(f"{value} °F = {f_to_c(value):.1f} °C")


if __name__ == "__main__":
    main(sys.argv[1:])
