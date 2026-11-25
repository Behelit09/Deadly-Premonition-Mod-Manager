# Deadly Premonition Mod Manager

Portable Windows mod manager for *Deadly Premonition: The Director's Cut* (Python 3.14 + PySide6).

## Development Setup

```powershell
uv sync
uv run pytest -v
```

## Safety (R5)

All automated tests run strictly against isolated `tmp_path` directories and never access or modify any real game installation.
