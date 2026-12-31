# Stack backup

- **Date:** 2026-12-31
- **Status:** published
- **Published:** https://lnkd.in/p/gTCPirPT
- **Covers:** stage 16.1; README Sections 0.3 and 11
- **Image:** image.png (source: image.svg)

---

A self-hosted AI stack is easy to reinstall. Its memory is not.

Models can be downloaded again. Agent memories, chat history, configuration and task history cannot. So I implemented a daily backup for my local AI stack (Ollama, Open WebUI, Hermes Agent, CrewAI, Mem0, Qdrant and Paperclip) and restored it from both disks before trusting it.

What it does:

→ Stops the services that write data, exports the databases, copies the folders and restarts the services: 53 seconds of downtime.

→ Restarts them even if a step fails, and keeps the last good copy.

→ Checks every SQLite database, hashes every file, writes a single archive and reads it back from the disk before replacing the previous one.

→ Uses an exceptions list only. Folders are copied whole, so a new file is in the backup by default, and an unknown container triggers a warning.

→ Sends a Telegram message when something fails, plus a weekly summary.

What it does not do:

→ It does not copy the models, only their list and configuration files.

→ It does not go to the cloud. The archive holds secrets, so it stays on local disks. The external copy is encrypted.

→ It does not yet prove a full rebuild on a clean machine. The archive comes back with every file identical; opening it in parallel containers is the next step.

The detail that is easy to miss: some data lives where no volume or folder list shows it. Open WebUI, for example, generates its secret key inside the container by default, outside the data volume. Back up only the volume and the key is gone.

The script, the exceptions list and the restore procedure are in the repository: https://github.com/RizzoAdm/AI

#SelfHosted #LocalAI #Backup #Homelab #Python
