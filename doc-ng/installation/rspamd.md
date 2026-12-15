---
title: Rspamd
description: Configure Rspamd to filter Postfix mail and sign it with DKIM keys managed by Modoboa on Debian.
---

# Rspamd

On a fresh Debian server with [Modoboa](modoboa) and [Postfix](postfix)
already running, use Rspamd for both spam filtering and DKIM signing.
Skip the [Amavis](amavis) and [OpenDKIM](opendkim) steps to avoid filtering
or signing mail twice.

Run the shell commands as root. These examples use `mail.example.net` as the
mail host and `modoboa` as the Modoboa service user and group.

## Install Rspamd and Redis

```sh
apt update
apt install rspamd redis-server openssl
systemctl enable --now redis-server
redis-cli ping
```

Expect `PONG`. This example uses the local Redis server on port 6379 for
both Modoboa's queues and Rspamd. Keep Redis bound to loopback.

## Connect Modoboa to Rspamd

In your instance's `settings.py`, add the Rspamd entry to the existing
`MODOBOA_APPS` tuple before `INSTALLED_APPS += MODOBOA_APPS`.

```python
    'modoboa.rspamd',
```

The [DKIM worker](modoboa#dkim-worker) processes the `dkim` queue as
`_rspamd`. It creates a private key in `/var/lib/dkim` with mode `0600`.
After successful key generation, Modoboa queues a map update for the
[general worker](modoboa#general-worker) on the `modoboa` queue.

Create the directory and both maps before saving the paths in Modoboa.

```sh
install -d -o _rspamd -g modoboa -m 0710 /var/lib/dkim
for map in /var/lib/dkim/selectors.path.map /var/lib/dkim/keys.path.map; do
  touch "$map"
  chown modoboa:_rspamd "$map"
  chmod 0640 "$map"
done
```

The `modoboa` user can traverse the directory and update the maps in place.
It cannot read or replace the keys. Rspamd can read both maps and its keys.

In the Supervisor configuration from the worker instructions, set
`user=_rspamd` for `modoboa-dkim-worker` and `user=modoboa` for
`modoboa-base-worker`. Make sure both users can run the instance's
`manage.py` in its virtual environment and access its settings, database
and Redis. Restart the Modoboa web application and both workers after
changing settings and permissions.

```sh
supervisorctl reread
supervisorctl update
supervisorctl restart modoboa-dkim-worker modoboa-base-worker
```

As a super administrator, check these global settings in Modoboa. The
two map paths must match the Rspamd configuration below.

| Setting | Value |
| --- | --- |
| Administration > DKIM keys storage directory (`dkim_keys_storage_dir`) | `/var/lib/dkim` |
| Rspamd > Selector map path (`selector_map_path`) | `/var/lib/dkim/selectors.path.map` |
| Rspamd > Key map path (`key_map_path`) | `/var/lib/dkim/keys.path.map` |

## Configure Rspamd

Create the following files in `/etc/rspamd/local.d/`. These examples use
the [Modoboa installer templates](https://github.com/modoboa/modoboa-installer/tree/61e1619afbb209dc571e091a61e9aa354afdedb6/modoboa_installer/scripts/files/rspamd/local.d).

### Redis and scanning

In `redis.conf`, point reads and writes at the local Redis server.

```txt
write_servers = "127.0.0.1:6379";
read_servers = "127.0.0.1:6379";
```

In `worker-proxy.inc`, let the proxy worker scan messages itself.

```txt
upstream "local" {
  self_scan = yes;
}
```

Disable the separate scanner in `worker-normal.inc`.

```txt
enabled = false;
```

### DKIM and ARC

Put the same configuration in both `dkim_signing.conf` and `arc.conf`.
The maps associate each domain with its selector and private key. Disabling fallback
prevents Rspamd from trying a default key when a lookup fails.

```txt
try_fallback = false;
selector_map = "/var/lib/dkim/selectors.path.map";
path_map = "/var/lib/dkim/keys.path.map";
```

### DMARC

In `dmarc.conf`, replace `mail.example.net` with your mail host and use a
working postmaster address for reports.

```txt
actions {
  reject = "reject";
  quarantine = "add header";
  softfail = "no action";
}

reporting {
  enabled = true;
  email = "postmaster@mail.example.net";
  domain = "mail.example.net";
  org_name = "mail.example.net";
  report_local_controller = false;
  from_name = "mail.example.net DMARC REPORT";
  msgid_from = "rspamd";
}
```

### Optional score adjustment for authenticated senders

Use both files below to subtract five points from the spam score for
authenticated submissions and skip the RBL and SPF checks for those
messages. Omit both files to keep the default policy.

Assign the weight in `groups.conf`.

```txt
symbols {
  "WHITELIST_AUTHENTICATED" {
    weight = -5;
  }
}
```

Apply the symbol to authenticated mail in `settings.conf`.

```txt
authenticated {
  priority = high;
  authenticated = yes;
  apply {
    groups_disabled = ["rbl", "spf"];
  }
  symbols ["WHITELIST_AUTHENTICATED"];
}
```

### Controller password

Generate a [controller password hash](https://docs.rspamd.com/workers/controller/)
interactively. Write the hash to `worker-controller.inc` for both read access
(`password`) and administrative commands (`enable_password`).

```sh
file=/etc/rspamd/local.d/worker-controller.inc
hash=$(rspamadm pw) && test -n "$hash" &&
  install -o root -g _rspamd -m 0640 /dev/null "$file" &&
  printf 'password = "%s";\nenable_password = "%s";\n' "$hash" "$hash" > "$file"
unset hash
```

## Connect Postfix

Configure the Rspamd Milter in `/etc/postfix/main.cf`.

```txt
smtpd_milters = inet:localhost:11332
non_smtpd_milters = inet:localhost:11332
milter_protocol = 6
milter_default_action = accept
```

Postfix sends SMTP mail and local non-SMTP submissions to the Rspamd proxy
on port 11332 using version 6 of the [Milter protocol](https://docs.rspamd.com/tutorials/integration/).
With `milter_default_action = accept`, Postfix continues accepting mail
if Rspamd is unavailable. Those messages bypass scanning and signing.

Check both configurations before applying them. Restart Rspamd to pick
up the new files if Debian started it during installation.

```sh
rspamadm configtest &&
  postfix check &&
  systemctl enable rspamd &&
  systemctl restart rspamd &&
  systemctl reload postfix
```

## Test scanning and signing

In Modoboa, create a new local test domain such as `example.org`, enable
DKIM and set the selector to `modoboa`. Use a new domain to avoid
[rotating an existing key](https://github.com/modoboa/modoboa/discussions/4012).
Once both queues have processed the jobs, run this test. It should print
both map entries and `DKIM maps and permissions OK`.

```sh
cd /var/lib/dkim &&
  runuser -u _rspamd -- grep -Fx 'example.org modoboa' selectors.path.map &&
  runuser -u _rspamd -- grep -Fx 'example.org /var/lib/dkim/example.org.pem' keys.path.map &&
  runuser -u modoboa -- test -w selectors.path.map &&
  runuser -u modoboa -- test -w keys.path.map &&
  runuser -u modoboa -- test ! -w . &&
  runuser -u modoboa -- test ! -r example.org.pem &&
  runuser -u _rspamd -- test -r example.org.pem &&
  runuser -u _rspamd -- test -s example.org.pem &&
  echo 'DKIM maps and permissions OK'
```

Create a mailbox on the test domain. Use your mail client to submit a
message over authenticated SMTP from that mailbox to itself. Look for its
Message-ID in `/var/log/rspamd/rspamd.log` or `journalctl -u rspamd`.
The scan entry should include `DKIM_SIGNED` and the authenticated user.
Open the delivered message's raw headers and check that `DKIM-Signature`
contains both `d=example.org` and `s=modoboa`. For a live domain, publish
the public key shown by Modoboa in DNS at `modoboa._domainkey` before
sending mail externally.

## Optional Nginx dashboard

Keep the controller on loopback. To access it through the Modoboa HTTPS
server, add this location to the existing Nginx server block. Replace
`192.0.2.10` with your administrator's trusted IP address.

```nginx
location /rspamd/ {
    allow 192.0.2.10;
    deny all;
    proxy_pass http://127.0.0.1:11334/;
    proxy_set_header Host $host;
    proxy_set_header X-Forwarded-For $remote_addr;
}
```

Run `nginx -t && systemctl reload nginx`. Set Modoboa's Rspamd dashboard
location to `/rspamd/` and sign in with the controller password.
