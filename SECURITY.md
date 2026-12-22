# Security policy

OnPremVault handles complete copies of an organisation's mail and documents.
Please report security issues privately.

## Reporting a vulnerability

Use GitHub's **private vulnerability reporting**: on this repository, open the
*Security* tab and choose *Report a vulnerability*. Please do not open a public issue.

Include what you found, how to reproduce it, and which version or commit is affected.
You will get an acknowledgement as soon as possible.

## Supported versions

The project is in early development. Only the latest commit on `main` receives fixes.

## Design principles relevant to security

- Read-only Microsoft Graph application permissions, certificate authentication only
- No secrets on the data disk, in logs or in the repository
- No telemetry
