# ClinicFlow AI

AI front desk for small dental & medical clinics. **Synthetic data only.**

## Setup

Requires Python 3.12+.

```bash
python3.12 -m venv .venv
source .venv/bin/activate
pip install -r requirements.txt
cp .env.example .env
```

## Create a demo database

```bash
python -m data.seed      # wipes and recreates clinicflow.db with fake data
```

## Run tests

```bash
pytest
```
