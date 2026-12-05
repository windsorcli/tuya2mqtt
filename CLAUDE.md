# tuya2mqtt: Claude Code context

## Non-negotiable rules

1. **Code comments.** Describe current behavior and non-obvious constraints only. Do not cite issues, PRs, or ADRs. Do not narrate reasoning or change history. Keep each comment to one line of about 15 words. Match the comment density of the surrounding file.

2. **Prose.** Write all prose in Simplified Technical English.

3. **Planning docs.** This repo keeps no ADRs, plans, roadmaps, or release charters. It holds only product code and user docs.

4. **Secrets.** Never commit a Tuya local key, device ID, MQTT password, or cloud credential. Read each from the environment or a mounted file.

5. **Dependencies.** Pin every dependency by hash in the lock file. Pin every container base image and GitHub Action by digest.

6. **Container.** The image runs as a non-root user with a read-only root filesystem. Do not add a shell or a package manager to the final image.

7. **PRs.** Give each PR one type label: `bug`, `chore`, `feature`, or `documentation`. Add `breaking` for a breaking change. Do not use any other label.
