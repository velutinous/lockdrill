# Security policy

## Supported versions

| Version | Supported |
|---|---|
| 0.1.x (beta) | Yes |

## Reporting a vulnerability

Please use GitHub's private vulnerability reporting
(**Security → Report a vulnerability** on this repository) and do not open a
public issue. Include the Lockdrill version, how you ran it and what an
attacker gains. You can expect an acknowledgement within a week.

Things that count as security issues here include:
- a way for Lockdrill to touch a database you did not make disposable;
- secrets reaching a report, log or the console;
- the HTML report running injected script;
- `import-schema` letting data, credentials or comments through.

The design and its limits are described in [docs/SECURITY_MODEL.md](docs/SECURITY_MODEL.md).
