# Security

Report a security problem in Novare privately, through GitHub's private vulnerability reporting. Please don't open a public issue for it, since everyone can read those.

To send a report, open the [Security tab](https://github.com/hwwilliams/novare/security) and press Report a vulnerability, or go straight to the [report form](https://github.com/hwwilliams/novare/security/advisories/new). Only you and the maintainer can see the report.

A security problem is one that lets someone harm the people who use Novare. One example is an Ansible repo made so that `novare check` or `novare plan` runs code from it. Another is a change that `novare plan` says needs no approval when it does.

Put these in the report:

- what the problem is, and what someone could do with it;
- the steps that show it, or a small repo that does;
- the Novare commit you used.

Leave out real host names, addresses and passwords. Made-up ones are enough.
