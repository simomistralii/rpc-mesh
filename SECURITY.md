# Security

## Reporting

Please use GitHub's private vulnerability reporting on this repository
(Security → Report a vulnerability). If that button is not shown, email
**iamsimoka@gmail.com** with the subject `[security] rpc-mesh`. Do not open a
public issue for a vulnerability. The
[shared security policy](https://github.com/simomistralii/.github/blob/main/SECURITY.md) says what happens next.

## What rpc-mesh promises

* It only talks to the endpoints in your config, after `check_endpoint` has
  accepted them: http or https, not a hosted RPC provider or explorer on the
  denylist, and on this machine unless `allow_nonlocal` is set for that chain.
* It does not follow redirects and ignores proxy environment variables, so node
  credentials only go to the URL you configured.
* `quorum` only runs read-only methods; `call` and `batch` refuse methods that
  change the chain; `send` broadcasts through one node and does not re-send
  after an ambiguous failure.
* `rpc-mesh serve` binds to 127.0.0.1 by default, checks the `Host` header,
  refuses browser `Origin`s unless allowed, takes only `application/json`
  bodies up to 1 MiB, and refuses broadcasts unless started with `--allow-send`.

## What it does not promise

* That your nodes tell the truth. A quorum of nodes that share an upstream or a
  client bug can agree on a wrong answer.
* Protection for credentials in the config file. Prefer `cookie_file` or
  `password_env` over writing a password into the config.
