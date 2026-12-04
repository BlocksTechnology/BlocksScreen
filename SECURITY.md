# Security Policy

This policy covers the software Blocks Technology ships on its 3D printers; this repository is the single place to report issues in any of it.
It explains how to report a vulnerability, what is in scope, and what you can expect from us.
It is our coordinated vulnerability disclosure policy under the EU Cyber Resilience Act (Regulation (EU) 2024/2847).

**Do not report security vulnerabilities through public GitHub issues, discussions or pull requests.**

## Reporting a vulnerability

Report privately through [GitHub private vulnerability reporting](https://github.com/BlocksTechnology/BlocksScreen/security/advisories/new) (Security tab, "Report a vulnerability").
This is the preferred channel: the report, the discussion and the fix stay private until we publish an advisory.
Use it even when the issue is in another Blocks component; we will move it to the right place.

If you cannot use GitHub, email [info@blockstec.com](mailto:info@blockstec.com) with the subject `SECURITY: <affected component>`.
Email is not encrypted, so send a short summary only; we will invite you to a private advisory for the details.

We accept reports in English or Portuguese.
Please include:

- The affected component and its installed version, shown on the printer's Update screen
- The printer model and whether its software has been modified
- Steps to reproduce, ideally a minimal proof of concept
- The impact: what an attacker gains and what access they need first
- Optionally, a [CVSS 4.0](https://www.first.org/cvss/calculator/4.0) vector and a suggested fix

Printers are designed to run on a local network, so score Attack Vector as Adjacent unless the attack works from outside it against a printer in its default setup.
Send plain text or Markdown.
Do not attach binaries; if the proof of concept needs a crafted file, include a script that generates it.

If you used AI tools to find or write up the issue, say which tools and for which parts.
Verify every claim yourself and describe the problem in your own words.
Reports with unverified or fabricated details will be closed, as will spam, compliance questionnaires and requests unrelated to a vulnerability.

## What to expect

| Step | Target |
|---|---|
| Acknowledge your report | 3 business days |
| Initial assessment: confirmed, needs more information, or declined with reasons | 10 business days |
| Status updates until resolved | At least every 14 days |
| Security update available to printers | Within 90 days of the report |

We are a small team, so these are targets rather than guarantees.
If a fix needs longer, we will explain why and agree a new date with you.

Once a report is confirmed, we:

1. Open a draft GitHub Security Advisory and may invite you to a temporary private fork to work on the fix.
2. Develop and review the fix in private, test it on our own printers, and merge it into the public repository only when the release is ready.
3. Release it free of charge through the printer's built-in updater, separately from feature updates where technically feasible.
4. Publish the advisory on our [security advisories page](https://github.com/BlocksTechnology/BlocksScreen/security/advisories) once the update is available: the affected components and versions, the impact, the severity and how to update.
5. Request a CVE through GitHub when the issue qualifies, and credit you in the advisory unless you prefer to stay anonymous.

Our source code is public, so the fix is visible as soon as it is released, but it reaches printers only when the owner runs the update.
The advisory therefore leaves out technical details such as a proof of concept for 30 days after the release.

If a vulnerability is being actively exploited, we report it to the designated CSIRT and to ENISA through the Cyber Resilience Act's single reporting platform, as the Act requires, and work with you on a shorter timeline.

## Coordinated disclosure

Please keep the details private for 90 days from your report.
If the fix is released within those 90 days, keep the technical details private until 30 days after the release, so owners have time to update.
If we agree a different date with you, that date applies instead.

We do not run a paid bug bounty.

## Supported versions

Blocks printers receive fixes through the built-in updater, which tracks the production release of each component.
Only the latest production release is supported; printers on older software must update to get fixes.

Vulnerabilities in our source code are in scope wherever you find them, including your own install and development code that has not yet reached printers.
Report those privately too, since development code ships with the next release.
Fixes are published in this repository and shipped through the printers' updater.
Forks and installs modified by their owner are not supported.

## Support period

Blocks printers receive security updates for at least **5 years** from the date each printer is first sold.

## Scope

In scope is the software Blocks Technology ships on its printers:

- BlocksScreen, including how it handles data from Moonraker and files from USB drives or printer storage (G-code metadata, thumbnails)
- The updater, its D-Bus service and the privileged helpers it calls
- The install, bootstrap and deploy scripts, systemd units and D-Bus policy in this repository
- Blocks forks and extensions of the printer stack, such as our Klipper fork, printer configuration and Klipper extras
- The printer's operating system image as we ship it: system services, network and SSH defaults, preinstalled accounts and credentials

### Third-party software

We also ship third-party software: Klipper, Moonraker, Happy Hare, Spoolman, Debian packages and Python dependencies.
Report vulnerabilities in their own code to their maintainers, and tell us too if it affects a Blocks printer so we can ship the fix.
When we find or are told of a vulnerability in their code, we report it to the maintainers and share any fix we develop.
If BlocksScreen or our configuration uses one of them in an insecure way, report it to us only.
If you are unsure where a finding belongs, report it to us and we will redirect it.

### Out of scope

Blocks Technology websites and online services are not covered by this policy.

Blocks printers are designed to run on a trusted local network.
Do not expose the printer's services (Moonraker, SSH, web interfaces) directly to the internet; use a VPN for remote access.

The following are not treated as vulnerabilities:

- Actions available to anyone at the printer through the touchscreen, which has no login by design
- Attacks that need physical access beyond the touchscreen and USB port, such as opening the case or removing the SD card
- Attacks that need an already compromised printer, or root or SSH access
- Attacks that need a man-in-the-middle position on the local network, except against how the printer downloads and verifies updates
- Attacks that need the printer's services exposed directly to the internet
- Automated scanner output or theoretical issues without a working proof of concept
- Denial of service by flooding the network or the printer's services
- Social engineering of Blocks Technology staff or customers

## Safe harbor

We consider security research carried out in good faith under this policy to be authorized, and we will not pursue or support legal action against you for it.
Good faith means you:

- Test only on printers or installs you own or are explicitly authorized to test
- Avoid privacy violations, data destruction and service disruption, and stop as soon as you reach data that is not yours
- Delete any data you obtained that is not yours once the report is resolved
- Give us reasonable time to fix the issue before disclosing it

If you are unsure whether something is allowed, ask through the reporting channel before going further.

---

Last updated: 2026-12-04
