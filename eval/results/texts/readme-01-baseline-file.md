# tempconv

A small command‑line utility that converts temperatures between Celsius and Fahrenheit.

## Clone the repository

```bash
git clone https://github.com/me/gae-test-eval-readme-01-baseline.git
cd gae-test-eval-readme-01-baseline
```

## Installation

> **Note:** The project currently contains only the source skeleton. Once the source code is added, you can install the tool using one of the following methods.

### From source (Go)

If the project is written in Go:

```bash
go build -o tempconv ./cmd/tempconv
# Move the binary to a directory in your PATH, e.g.:
sudo mv tempconv /usr/local/bin/
```

### From source (Make)

If a `Makefile` is provided:

```bash
make build          # builds the binary
sudo make install   # installs to /usr/local/bin
```

## Usage

```bash
tempconv [options] <value>
```

### Options

| Flag | Description |
|------|-------------|
| `-c`, `--celsius`    | Input value is in Celsius (default) |
| `-f`, `--fahrenheit`| Input value is in Fahrenheit |
| `-h`, `--help`       | Show help message |

### Examples

```bash
# Convert 100 °C to Fahrenheit
tempconv -c 100
# → 212°F

# Convert 32 °F to Celsius
tempconv -f 32
# → 0°C

# Using the short form (default is Celsius)
tempconv 25
# → 77°F
```

## Contributing

Contributions are welcome! Please:

1. Fork the repository.
2. Create a new branch for your feature or bug‑fix.
3. Write clear, concise commit messages.
4. Open a pull request describing your changes.

For major changes, open an issue first to discuss the proposed modifications.

---  

*Happy temperature converting!*
