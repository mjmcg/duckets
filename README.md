# Duckets

Duckets is a self-hosted, open-source app for one household: see where you stand across brokerage,
retirement, Roth, HSA, employer stock awards, deferred compensation and real estate, and (in later
phases) plan retirement, taxes and withdrawals. It is under early development.

## After cloning

Install the data guard before your first commit. It refuses commits and pushes that contain
financial files or your personal details:

```bash
brew install gitleaks
scripts/install-hooks.sh
```

The guard needs a private denylist at `~/.config/duckets/denylist.txt` (one entry per line:
names, employers, address, account numbers, distinctive amounts). It never goes in the repo.

## License

AGPL-3.0. Duckets builds on other open-source projects; see [CREDITS.md](CREDITS.md).
