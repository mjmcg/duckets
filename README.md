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

## The server key

Duckets encrypts your data with one key, which you make and keep: every household, and the file with everyone's sign-ins. Only the list of household names stays readable. Reading a Quicken file also makes a short-lived, unencrypted copy in the computer's temporary folder; a crash can leave it behind. Without the key, nobody can open your data, you included, so save a copy in a password manager.

Make it once, in a file outside the data folder and outside any git repository:

```bash
(umask 077 && set -C && openssl rand -base64 32 > ~/duckets-server.key)
```

If it says the file exists, you already have a key: keep it. Then tell Duckets where it is:

```bash
export DUCKETS_KEY_FILE=~/duckets-server.key
```

Never change or replace the file once Duckets has data. If you back up the whole computer, leave the key out or encrypt that backup.

## If an Admin is locked out

If an Admin can't sign in, or their password is locked after 10 wrong tries, and no other Admin can help, stop Duckets. Then, on the computer that runs it and with the same settings, run:

```bash
duckets reset-admin you@example.com
```

It prints a link that works once, for 24 hours. Anyone with the link can take over the account, so don't share it. A proxy in front of Duckets may record the link in its log, so finish the reset as soon as you open it: after that the link is useless. Start Duckets again, open the link and choose a new password or passkey. That signs you out everywhere and removes your old password, passkeys and authenticator.

If Duckets then says it only listens on this computer, start it without `DUCKETS_HOST`, `DUCKETS_TRUSTED_PROXIES`, `DUCKETS_TLS_CERT` and `DUCKETS_TLS_KEY`, open the link at localhost (the start-up line shows the address) and choose a password. After that, start it as usual.

## License

AGPL-3.0. Duckets builds on other open-source projects; see [CREDITS.md](CREDITS.md).

### Name and logo

The Duckets name and logo aren't covered by the AGPL-3.0 license. Please ask before using them for a fork or another project. You may pass along the unchanged logo with unmodified copies of Duckets.
