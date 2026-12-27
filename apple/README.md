# Install Walk on iPhone and Apple Watch

The deployment targets are iOS 17 and watchOS 10. Use an Xcode version that supports the OS on your devices. The project-free assistant runs on a supported iPhone with iOS 26 or later and Apple Intelligence available.

## Install a development build

1. Install Xcode and XcodeGen and sign in to your Apple developer account in Xcode.
2. From the repo root, run `xcodegen generate --spec apple/project.yml`, then open `apple/Walk.xcodeproj`.
3. Choose your own development team and a unique base bundle ID. The Watch app and companion relationship are derived from the same base ID. You can pass the settings as build arguments without saving your team ID in the repository.
4. Connect your unlocked iPhone by USB. Enable Developer Mode on the iPhone and on the paired Watch if prompted. Keep the Watch unlocked and nearby for its first installation.

Use your own values for the variables below:

```sh
iphone_id="YOUR_IPHONE_DEVICE_ID"
team_id="YOUR_DEVELOPMENT_TEAM_ID"
bundle_id="com.example.mywalk"
xcodebuild -project apple/Walk.xcodeproj -scheme Walk -configuration Debug \
  -destination "id=$iphone_id" -derivedDataPath build/device \
  DEVELOPMENT_TEAM="$team_id" WALK_BUNDLE_ID="$bundle_id" \
  -allowProvisioningUpdates -allowProvisioningDeviceRegistration build
xcrun devicectl device install app --device "$iphone_id" \
  build/device/Build/Products/Debug-iphoneos/Walk.app
```

Run `xcrun devicectl list devices` to find the device ID. To install the Watch companion separately, select the **WalkWatch** scheme and your Watch in Xcode. Its development profile must cover the Watch.

Open Walk and tap **Ask Walk** for the project-free conversation. For live dictation, allow speech recognition and microphone access when prompted. You can grant iPhone speech recognition for Watch use from **Enable Watch dictation** on the iPhone home screen.

On Watch, leave Walk open to hear new bridge replies automatically. New replies wait in **Queue**. Tap **Dictate reply**, speak, then say **“send reply”** to send and move to the next queued reply. While the microphone is open, say **“Next”** on its own to skip, or **“Stop”** or **“OK Stop”** to pause playback and keep the reply in your queue. Text entry and system dictation are available as backups.

On the Watch home screen in Walk, tap **Enable reply notifications** and allow alerts. While Walk is offscreen, the paired iPhone can relay new replies and the Watch can show a notification. Delivery depends on device connectivity and when iOS and watchOS grant background refresh time. Tap the notification to open the queue and start playback.

## Pair the iPhone with a Mac bridge

Use an installed development build. Install [uv](https://docs.astral.sh/uv/), OpenSSL 3, and the provider CLIs you plan to use. For Codex, sign in to the Codex CLI on the Mac.

```sh
uv venv --python 3.12 .venv
uv pip install --python .venv/bin/python fastapi uvicorn python-multipart httpx
WALK_IOS_BUNDLE_ID="$bundle_id" apple/pair-mac.zsh "$iphone_id"
WALK_WORKSPACES_ROOT="$HOME/Developer" apple/start-mac.zsh
```

Set `WALK_WORKSPACES_ROOT` to your project folder. Reopen Walk on the iPhone and select **Mac**. Keep both devices on the same LAN and the Mac awake. The pairing script copies the certificate and login directly to your development build over the trusted device connection.

The listener defaults to port 18770. Set the same `WALK_MAC_PORT` when running both scripts to use a different port. If the LAN interface is different, pass `WALK_MAC_ADDRESS` to the start script. Mac bridge state is stored in `~/Library/Application Support/WalkLocal`.

### Kokoro speech

Install FFmpeg and eSpeak NG, and add the speech dependencies to the optional Mac bridge environment:

```sh
brew install ffmpeg espeak-ng
kokoro_env="$HOME/Library/Application Support/WalkLocal/kokoro-venv"
uv venv --python 3.12 "$kokoro_env"
uv pip install --python "$kokoro_env/bin/python" 'torch==2.8.0' kokoro soundfile \
  'en-core-web-sm @ https://github.com/explosion/spacy-models/releases/download/en_core_web_sm-3.8.0/en_core_web_sm-3.8.0-py3-none-any.whl'
apple/start-mac.zsh
```

The model is downloaded on first use. Walk’s Listen controls on iPhone and Apple Watch use Kokoro. The iPhone sends the selected answer to the paired Mac bridge if available, or to the selected desktop bridge, and plays the audio locally or relays it to the Watch. Listening to an on-device answer also sends its text to the bridge. Siri’s spoken dialogs use the Siri voice.

## Connect the native apps to a Windows bridge

Set up the Python dependencies using the [Windows instructions](../README.md#run-the-desktop-bridge). In PowerShell, run:

```powershell
$env:WALK_WORKSPACES_ROOT = 'C:\Projects'
.\Start-WalkMobile.ps1
.\Start-WalkMobile.ps1 -ShowLogin
```

The mobile service listens on loopback port 18768. To connect from iPhone, place it behind a trusted **HTTPS** reverse proxy accessible only to your devices. For example, [Tailscale Serve](https://tailscale.com/docs/reference/tailscale-cli/serve) can proxy `http://127.0.0.1:18768` inside your tailnet. Enter the HTTPS origin shown by your proxy under **Bridge address** in Walk, then enter your Walk password.

The app associates the login with the origin you entered. For Safari pairing, pass the same private HTTPS origin as `-BridgeUrl` when requesting a QR code with `-QrFile`. Treat the QR image and pairing data as credentials.
