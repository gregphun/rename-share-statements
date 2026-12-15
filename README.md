# rename-share-statements

Renames Australian share registry and managed fund (mutual fund) correspondence
PDFs to a consistent naming convention, using a local [Ollama](https://ollama.com)
vision model to read each statement.

## Naming conventions

| Kind | Pattern | Example |
|---|---|---|
| Shares | `{ASX}{HIN4}_FY{YYYY}_{Type}-{YYYYMMDD}.pdf` | `SUN8060_FY2024_Dividend-20240411.pdf` |
| Funds (BT) | `{MGR}_FY{YYYY}_{Type}_{FUND}-{YYYYMMDD}.pdf` | `BT_FY2026_Tax_Statement_EUR-20260722.pdf` |

- `HIN4` is the last 4 digits of the HIN (holder number).
- `FY` is the Australian financial year (1 July – 30 June) the payment or
  statement applies to, as stated on the document.
- `Type` is normalised to a small canonical set: Dividend, Special Dividend,
  Capital Return, Tax Stmt/Tax Statement, Annual Stmt/Annual Statement,
  Periodic Statement, Quarterly Stmt/Quarterly Statement, Distribution,
  Interest. Unrecognised types are used as-is (spaces become underscores).
- The date is the payment date for dividends, distributions, capital returns
  and interest; otherwise the correspondence/issue date of the statement.
- File names that already follow either pattern are skipped, so the tool is
  safe to re-run.

## Requirements

- Python 3.9+
- [Ollama](https://ollama.com) running locally with a **vision-capable** model pulled

```
pip install -r requirements.txt
ollama pull gemma3:4b
```

> **Model note:** the default model tag is `gemma4:e4b` (pass `--model` to
> change it). Ollama does not currently publish a model under that tag, and
> `gemma3n` models are text/audio only — no vision. If the default fails or
> produces poor results, pull and use a multimodal Gemma 3 model, e.g.
> `ollama pull gemma3:4b` and run with `--model gemma3:4b` (or `gemma3:12b`
> for better accuracy on dense statement tables).

## Usage

```
python rename_statements.py /path/to/pdf/folder
```

Useful flags:

| Flag | Default | Purpose |
|---|---|---|
| `--dry-run` | off | Print planned renames without touching any file |
| `--model TAG` | `gemma4:e4b` | Ollama model tag |
| `--host URL` | `http://localhost:11434` | Ollama base URL |
| `--pages N` | `2` | Leading PDF pages sent to the model |
| `--dpi N` | `150` | Render resolution (raise for small print) |
| `--min-confidence X` | `0.7` | Minimum model confidence to allow a rename |
| `--recursive` | off | Include subfolders |

### Behaviour

- Each PDF's first pages are rendered to images (plus any embedded text) and
  sent to the model, which returns structured JSON metadata.
- Every field is validated (ASX code format, 4-digit HIN suffix, fund code,
  financial year, calendar date, FY/payment-date consistency for payment-type
  statements) and the model's confidence must meet the threshold.
- Files that fail validation, cannot be read, or yield non-JSON model output
  are **left untouched** and reported as `SKIP`/`ERROR` on the console, so a
  re-run (or a manual rename) can pick them up.
- Name collisions get a `-2`, `-3`, … suffix before `.pdf`.

## Verification tips

Run with `--dry-run` first and review the proposed names before renaming.
