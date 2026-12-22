# NENELoBo (ネネロボ)

NENELoBo is a Discord bot designed specifically for the game **Project Sekai: Colorful Stage! feat. Hatsune Miku**. It allows players to easily track their scores, find songs based on detailed criteria, and receive in-game announcements directly on Discord.

## Features
- **Note Evaluator**: Automatically calculates scores from screenshots of your gameplay.
- **News Extractor**: Retrieves the latest in-game announcements and updates.
- **Lookup Bot**: Advanced song search with filters like difficulty, BPM, and total notes.
- **Member Verification**: Optional web-based join verification (Discord OAuth2 + quiz + Cloudflare Turnstile) integrated from toS-Verify-Bot. Disabled unless `VERIFY_*` env vars are set; see `docs/operations.md`.
- **Temporary Channels**: Ticket panels (private consultation channels with transcripts on close) and temporary voice channels (join-to-create personal rooms, or overflow rooms that keep one spare VC), each optionally paired with a text channel for listeners. Configured in Discord via `/ticket panel` and `/temp-voice setup`; see `docs/operations.md`.

We welcome contributions! To contribute:

1. Fork this repository.
2. Create a new branch (`git checkout -b feature-name`).
3. Make your changes and commit them (`git commit -am 'Add feature'`).
4. Push to the branch (`git push origin feature-name`).
5. Open a pull request.

Please ensure that your code follows the project’s style guidelines.

## License

This project is licensed under the GNU Affero General Public License v3.0 - see the [LICENSE](LICENSE) file for details.
