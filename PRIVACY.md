# Privacy policy

jobhunter is a personal, open-source tool. Its only user is the person who runs it on their own computer. There is no hosted service, no account system and no server operated by the author.

## What it accesses

- **Gmail, read-only** (`gmail.readonly`). It reads job-alert emails and replies from companies about job applications. It cannot send, delete or change email.
- **Telegram**, through the user's own bot, to send the user their digest and updates.

## Where data goes

- Everything it stores (job postings, application status, the user's profile, OAuth tokens) stays in a local `data/` folder on the user's computer.
- To score postings and read emails, the text of job-alert emails, and of inbox emails that look like hiring mail, is sent to the Claude API (Anthropic) using the user's own API key. Other emails are checked locally and never leave the computer.
- Nothing is sold, shared with third parties, or used for advertising. The author receives no data.

## Removing access and data

- Revoke Gmail access at any time at <https://myaccount.google.com/permissions>.
- Delete the local `data/` folder to delete everything the tool stored.

## Contact

Questions: open an issue at <https://github.com/evginayd/job-hunter-agent/issues>.
