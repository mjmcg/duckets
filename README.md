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

## Backups

Duckets backs everything up once a day while it runs: from 3:00 at night, or when it starts if that day has no backup yet. 3:00 is the server's own time, which in a container is UTC unless you set `TZ`.

To make one yourself, stop Duckets, then run this with the same settings:

```bash
duckets backup
```

A backup is one ZIP file with everyone's sign-ins and every household, encrypted as they are on disk. Without the key it shows only when and why it was made, Duckets' version, and each household's id and whether it was copied cleanly. A damaged household is left out, and the backup says so. `duckets backups` lists the backups you have, and `duckets backups BACKUP` lists the households in one, whether Duckets is running or not.

After each daily backup, Duckets deletes the old ones. It keeps the last 7 daily ones and 3 weekly ones from before those, and the newest good copy of every household however old it is. Backups made before an update, a restore or a delete are deleted after 30 days. Duckets never deletes one you made yourself. Once a week it checks that every backup still opens.

Backups go in the data folder unless you choose another place, and there a failed disk takes them too. Set `DUCKETS_BACKUP_DIR` to a folder on another disk or a NAS:

```bash
export DUCKETS_BACKUP_DIR=/mnt/nas/duckets-backups
```

For a Docker install, put it in the `.env` file, as the path Duckets sees inside the container. The folder must exist: Duckets doesn't make it, because a missing folder usually means its drive isn't connected. If you run more than one Duckets, give each a backup folder of its own: sharing one, they can overwrite or delete each other's backups. Never keep a backup in the data folder's `work` folder: Duckets empties it.

The server key is never in a backup, and no Full backup opens without it. Keep a copy somewhere else, such as a password manager, and never in the backup folder.

Duckets doesn't tell you yet when a backup fails: look for `Job backup:` in its log.

## Taking a household with you

A Household export is one household in one file, to move to another Duckets, open in another program or keep for yourself. Stop Duckets, find the household's id with `duckets households`, then run this with the same settings:

```bash
duckets households export ID FILE
```

It asks twice for a passphrase of at least 12 characters. The file is an SQLite database encrypted with it (SQLCipher 4, standard settings), and needs no server key. Duckets doesn't keep the passphrase: if you lose it, nobody can open the file. To give the passphrase from a script, pipe it in as one line.

To open the file in any SQLite program, make it without encryption. Anyone who gets that file can read everything in it:

```bash
duckets households export ID FILE --no-encryption
```

It holds all the household's data: people, accounts, transactions, holdings, prices, and everything you've typed, notes included. It leaves out who can sign in, invites, the household's security log, the saved price key and where the Quicken file is. It isn't a Full backup, and `duckets restore` can't read it.

To bring one in, stop the Duckets it's going to, then run this there. It asks for the passphrase if the file has one:

```bash
duckets households import FILE
```

It always makes a new household, so nothing that's there is changed. If its name is taken, give another with `--name`. Only Admins can open it until you invite people. Enter its price key and Quicken file again if it had them. The file can be up to 200 MB, and the Duckets it's going to must be the same version or newer.

For spreadsheets instead, run this. It too needs Duckets stopped:

```bash
duckets households spreadsheets ID FILE
```

`FILE` is a ZIP of four CSV files, `accounts.csv`, `transactions.csv`, `holdings.csv` and `prices.csv`, for Excel or Numbers. It isn't encrypted: anyone who gets it can read it, whole account numbers in names and memos included. Duckets can't read it back.

Text that could run as a formula has a `'` in front. Unzip the file first. In Excel, don't open a CSV file with a double-click. Import each one with Data, then From Text/CSV. If the preview isn't split at commas, choose Comma as the delimiter. In Numbers, check that it's split at commas too. Otherwise the `'` may not protect you.

An account's amounts don't always add up to its balance. Some accounts start from Quicken's tax lots, ignoring earlier transactions. Others show the holdings Quicken has, which the transactions needn't add up to. Balances and holdings count transactions up to `balance_date` and use the newest prices, but `transactions.csv` has later transactions too.

## Restoring

Stop Duckets first, and use the same settings. In these commands `BACKUP` is a name from `duckets backups`, or the full path of the file. Without `--yes`, each only says what it would do.

**One household.** Find its id with `duckets backups BACKUP`, then run:

```bash
duckets restore BACKUP --household ID --yes
```

It replaces that household and nothing else, after backing up today's data. It also brings back one that was removed; if its name is taken by now, give another with `--name`.

**Everything, onto a new computer.**

1. Install the same Duckets or a newer one. Don't start it yet.
2. Put the server key back from your copy, and set `DUCKETS_KEY_FILE` to it.
3. Set `DUCKETS_BACKUP_DIR` to your backup folder, or copy the backup to the computer, outside the data folder, and use its full path.
4. Run:

   ```bash
   duckets restore BACKUP --yes
   ```

5. If it says a household wasn't restored, bring that one back now, from an older backup, with the command for one household above. The restore itself worked, so don't run it again. Don't start Duckets before this: once it runs, it can delete the old backups that household is in. Only Admins can open that household until you invite people to it again.
6. Start Duckets. Everyone signs in again.

People, roles and passwords are as they were when the backup was made, so check Settings, Users for anyone you've removed since.

If the command stops with an error before it says "Restored", there's nothing to delete. Fix what it says, then run it again. If it says the data folder already has data in it, keep that folder: it holds your data. Rename it, or set `DUCKETS_DATA_DIR` to a new folder.

If the computer stops during a restore, don't start Duckets: part of your data could be missing. If there's a backup in the new data folder, move it out. Then delete that folder and run the command again.

## Deleting a household

Stop Duckets first, and use the same settings. Find the household's id with `duckets households`, then run this. Without `--yes`, it only says what it would do.

```bash
duckets households remove ID --yes
```

Duckets backs everything up, then deletes the household's file and everyone's access to it. If the backup fails, nothing is deleted. A damaged household can't be backed up, so what's in it is gone for good: the command says so if you run it without `--yes` first.

People keep their sign-ins, other households aren't touched, and your backups stay. The one made first is deleted after 30 days, and the daily and weekly ones go as they always do. After that the household is only in a Household export or a Full backup you made yourself. If you may want it later, first make a Household export (see "Taking a household with you") or run `duckets backup`.

To bring it back, import the Household export, or restore that one household from a Full backup that has it, as above. Only Admins can open it until you invite people again.

If Duckets says the household's file couldn't be removed, run the command again.

## Going back after an update

Before an update changes your data, Duckets makes sure there's a backup of it. An older version can't open the data after that, but it can restore that backup. The older version must be able to restore everything, as above. Versions from before that was added can't: they have no `duckets restore`, or it restores only one household.

1. Stop Duckets.
2. Rename the data folder (on Linux `~/.local/share/duckets`, unless you set `DUCKETS_DATA_DIR`).
3. Put the older version back.
4. Find your newest backup. Look in your backup folder, if you set one, and in the `backups` folder inside the data folder you renamed. The date and time are in each name: `duckets-full-20270102T030405Z-daily.zip` was made on 2 January 2027 at 03:04:05 UTC.
5. With the older version, restore everything from it. Give its full path:

   ```bash
   duckets restore /full/path/to/BACKUP --yes
   ```

   If Duckets says a newer Duckets made it, use the backup before it, and so on until one is accepted. That's the newest one the older version can open. It can be from after the update, if the update didn't change how your data is stored.
6. If it says a household wasn't restored, do step 5 under "Restoring" now, with the full path of an older backup.
7. Start Duckets.

Anything done since that backup is only in the folder you renamed. Keep that folder until you're sure. If the computer stops during the restore, do what "Restoring" says, and never delete the folder you renamed.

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
