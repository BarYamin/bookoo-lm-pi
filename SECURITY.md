# Security Policy

## Supported Versions

Security fixes are released on the latest **Stable** release (`main`) and previewed on the **Beta** channel (`beta`).

| Version | Supported |
| --- | --- |
| Latest Stable (`v1.5.x`) | Yes |
| Latest Beta (`v1.5.x-beta.N`) | Yes |
| Older releases | Upgrade via Web Portal OTA or `install-deb.sh` |

## Deployment Threat Model

`bookoo-lm-pi` is designed strictly for **trusted private home LANs**:

- **Never expose the Web Portal (port `80` / `8080`) to the public internet** (do not port-forward or reverse-proxy it without authentication).
- The Web Portal enforces **CSRF protection** (`Origin` and `Sec-Fetch-Site` validation on all mutating requests) and standard browser security headers (`CSP`, `X-Frame-Options: SAMEORIGIN`, `X-Content-Type-Options: nosniff`, `Referrer-Policy: no-referrer`) so malicious public websites visited from your phone/laptop cannot trigger bridge actions or OTA updates on your LAN.
- An **opt-in Portal Access Lock** can be enabled directly in **System → Portal Access Lock** for shared Wi-Fi networks. Only a salted `PBKDF2-HMAC-SHA256` digest (`100,000` iterations) is stored on disk (`/var/lib/bookoo-lm-pi/auth.json`, mode `0600`) — never plaintext — with `HttpOnly; SameSite=Strict` session cookies, per-IP brute-force backoff, and `Authorization: Bearer` support for Home Assistant.
- Both `install-deb.sh` and in-app GitHub Releases OTA verify **HTTPS `github.com/<repo>/releases/download/` URLs** and **fail-closed SHA-256 checksums** (`SHA256SUMS.txt`), staging OTA packages exclusively in a `0700` root-owned directory (`/var/lib/bookoo-lm-pi/ota/`).
- No GitHub tokens, cloud credentials, or personal Wi-Fi secrets are stored or transmitted by the bridge.

## Reporting a Vulnerability

Please **do not** open a public GitHub issue for security vulnerabilities.

Instead, report privately via **GitHub Security Advisories** (**Security → Advisories → Report a vulnerability** on `BarYamin/bookoo-lm-pi`) with:
- A brief description of the issue and affected component (`ota_updater.py`, `web_server.py`, `install-deb.sh`, etc.)
- Steps to reproduce or proof-of-concept
- Any suggested fix (optional)

We will acknowledge reports promptly and coordinate a fix before public disclosure.
