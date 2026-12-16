# Contributing to `Kaptive-Web`

Contributions are welcome, and they are greatly appreciated!
Every little bit helps, and credit will always be given.

# Types of Contributions

## Report Bugs

Report bugs at https://github.com/klebgenomics/Kaptive-Web/issues

If you are reporting a bug, please include:

- Your operating system name and version (or browser version for UI issues).
- Any details about your local setup that might be helpful in troubleshooting.
- Detailed steps to reproduce the bug.

## Fix Bugs & Implement Features

Look through the GitHub issues for items tagged with "bug", "enhancement", or "help wanted".

# Get Started!

Ready to contribute? Here's how to set up `Kaptive-Web` for local development (assuming `uv` and `git` are installed):

1. Fork and clone the repository:

```bash
git clone git@github.com:YOUR_NAME/Kaptive-Web.git
cd Kaptive-Web
```

2. Sync the virtual environment and install `prek` git hooks:

```bash
uv sync --dev
uv run prek install
```

3. Install Chromium once if running Playwright browser E2E tests locally:

```bash
uv run playwright install chromium
```

4. Run formatting, linting, type checking, and tests before opening a pull request:

```bash
uv run ruff format --check src/ tests/
uv run ruff check src/ tests/
uv run ty check src/
uv run pytest
```
