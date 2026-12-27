# Walk

Walk lets you talk to an AI assistant away from your desk. Ask a question on your iPhone, dictate a follow-up from Apple Watch, and listen to the answer while you walk. You can also read the conversation and type whenever you prefer.

- **Ask Walk on iPhone** for a project-free conversation with Apple Intelligence. The on-device assistant can also open Walk screens for you.
- **Continue a desktop conversation** with Codex, Claude Code, or Antigravity through a private bridge you run yourself.
- **Use Siri** with “Ask Walk,” “Ask Walk on my iPhone,” or “Read my Walk answer.” Opening a desktop conversation makes it the default Siri target.
- **Reply by voice** with “send reply” to submit your dictation. A bridge with Kokoro can generate spoken replies for the Watch to play.

## Build locally

Install Xcode with iOS and watchOS support and install XcodeGen. Clone this repository, then run this command in the checkout:

```sh
brew install xcodegen
zsh apple/check-build.zsh
```

This builds the iPhone app with its embedded Watch app in `build/apple/`. It needs no Apple account, GitHub runner, or signing identity. To run on hardware, follow the [Apple installation guide](apple/README.md).

The hosted GitHub Actions build uses the same unsigned check. Your Mac can build the project directly without listening for GitHub Actions jobs.

## Run the desktop bridge

Use the bridge to connect Walk to desktop conversations or enable Kokoro playback. The iPhone’s on-device conversation can work with Apple Intelligence without a bridge.

- **Mac:** Follow the [pairing and bridge setup](apple/README.md#pair-the-iphone-with-a-mac-bridge). It uses a pinned certificate on your local network.
- **Windows browser:** Install [uv](https://docs.astral.sh/uv/), then run these commands in PowerShell:

  ```powershell
  uv venv --python 3.12 .venv
  uv pip install --python .venv\Scripts\python.exe -e .
  .\start_walk_bridge.ps1
  ```

  Open `http://127.0.0.1:8766` and use the login printed in your terminal. To allow the native apps to connect to Windows, [set up your own private HTTPS bridge](apple/README.md#connect-the-native-apps-to-a-windows-bridge).

## Where things live

| Directory | Contents |
| --- | --- |
| `apple/` | SwiftUI apps, Siri shortcuts, and the Watch-to-iPhone relay |
| `walk_bridge/` | Authenticated service, session adapters, and speech |
| `web/` | Browser interface |
| `tests/` | Bridge regression tests |

The bridge binds to loopback by default. The Mac pairing procedure opens a TLS listener on the chosen LAN interface. Run it on a network you trust. Local conversations, pairing credentials, signing files, and build outputs belong outside source control.
