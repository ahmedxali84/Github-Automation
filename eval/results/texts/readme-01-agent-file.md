# Temperature Converter CLI

A tiny command‑line utility that converts temperatures between Celsius and Fahrenheit.

## Clone the repository

```bash
git clone https://github.com/me/gae-test-eval-readme-01-agent.git
cd gae-test-eval-readme-01-agent
```

## Installation

The tool is written in Python and requires **Python 3.7+**.

```bash
# (optional) create a virtual environment
python -m venv venv
source venv/bin/activate   # on Windows: venv\Scripts\activate

# install the package in editable mode
pip install -e .
```

## Usage

```bash
tempconv [OPTIONS] VALUE
```

| Option | Description |
|--------|-------------|
| `-c`, `--celsius`   | Treat `VALUE` as Celsius and output Fahrenheit |
| `-f`, `--fahrenheit`| Treat `VALUE` as Fahrenheit and output Celsius |
| `-h`, `--help`      | Show help message and exit |

If no option is provided, the tool will infer the scale from the suffix (`C` or `F`) attached to the value.

### Examples

```bash
# Convert 25°C to Fahrenheit
tempconv -c 25
# → 77.0°F

# Convert 77°F to Celsius
tempconv -f 77
# → 25.0°C

# Using suffix inference
tempconv 100C
# → 212.0°F

tempconv 212F
# → 100.0°C
```

## Contributing

Feel free to open issues or submit pull requests for improvements, bug fixes, or new features.

## License

This project is licensed under the MIT License.
