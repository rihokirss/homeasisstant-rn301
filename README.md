# Home Assistant Yamaha R-N301 Integration

[![Yamaha R-N301 installations reported to Home Assistant Analytics](https://img.shields.io/badge/dynamic/json?url=https%3A%2F%2Fanalytics.home-assistant.io%2Fcustom_integrations.json&query=%24.yamaha_rn301.total&label=installations&color=03A9F4&logo=homeassistant&logoColor=white)](https://analytics.home-assistant.io/custom_integrations.json)

This custom component for Home Assistant provides integration with the Yamaha R-N301 network receiver, enabling control of various functions like power, volume, source selection, and media playback.

**Requires Home Assistant 2024.11 or later** (tested with 2026.10 and 2026.12). Set up from the UI, with automatic discovery of the receiver on your network.

## Features

- **Power Control**: Turn your receiver on or off
- **Volume Control**: Adjust the volume, step it up or down, and mute
- **Source Selection**: Choose between inputs like Optical, CD, Line, and more
- **Media Playback**: Control media playback including play, pause, stop and track navigation, and shuffle and repeat for the Server input
- **Enhanced Media Information**: Display track info, station names, and frequencies
- **TUNER Preset Support**: Switch between the presets stored on the receiver using next/previous buttons (works even without signal lock)
- **Media Server Browsing**: Browse DLNA media servers (SERVER input) and play tracks directly in Home Assistant
- **NET RADIO Browse Media**: Browse and select internet radio stations directly in Home Assistant
- **Automatic Discovery**: Home Assistant finds the receiver on your network (SSDP) and offers to add it
- **Follows IP Changes**: When the receiver gets a new IP address from DHCP, Home Assistant updates it automatically
- **Config Flow**: Easy setup through Home Assistant UI with connection testing
- **Device Registry**: The receiver shows up as a device; the entity keeps its ID when settings change

## Installation

### Home Assistant Marketplace (recommended)

1. Sign in as an administrator and open **Settings → Marketplace**.
2. Search for **Yamaha R-N301** and open its listing.
3. Select **Install**, review the community content warning, and select **Install** again.
4. Restart Home Assistant if prompted.

If the setup page opens automatically, follow the prompts. Otherwise, follow [Set up the receiver](#set-up-the-receiver) below.

The [Marketplace](https://www.home-assistant.io/integrations/marketplace/) is built into Home Assistant. If your version doesn't include it, use the manual installation steps below.

### Manual installation

1. Download or clone this repository.
2. Copy the `custom_components/yamaha_rn301` folder into the `custom_components` directory in your Home Assistant configuration folder.
3. Restart Home Assistant.

### Set up the receiver

Go to **Settings → Devices & services → Integrations**.

- If Home Assistant discovered your **Yamaha R-N301**, select **Add** on its discovery card.
- Otherwise, select **Add integration**, search for **Yamaha R-N301**, and enter the receiver's IP address and an optional name.

### Legacy YAML configuration

1. Install the integration through Marketplace or manually, then skip the UI setup above.
2. Add the following to your `configuration.yaml`:

   ```yaml
   media_player:
     - platform: yamaha_rn301
       host: YOUR_RECEIVER_IP
       name: Yamaha R-N301
   ```

3. Replace `YOUR_RECEIVER_IP` with your receiver's IP address
4. Restart Home Assistant

## Usage

Once installed and configured, the Yamaha R-N301 will appear as a media player entity in Home Assistant. You can:

- Use the Lovelace UI to control power, volume, source selection, and media playback
- Create automations and scripts using the media player services
- Access different input sources with varying capabilities:
  - **Server**: Browse and play tracks; play/pause/stop/skip, shuffle and repeat
  - **Spotify, AirPlay**: Play/pause/stop/skip
  - **Net Radio**: Open **Browse media** to pick a YCast bookmark directly or browse station folders. Previous and Next cycle through bookmarks. Play reselects the last known station or starts the first bookmark. Stop ends the stream. Stations leave the selected input on Net Radio (see [NET RADIO After the vTuner Shutdown](#net-radio-after-the-vtuner-shutdown))
  - **TUNER Control**: Power, volume, source, preset switching via next/previous track buttons
  - **Optical, Coaxial, CD, Line** support power, volume, input selection and starting Home Assistant media

### Remote buttons

Receivers added through **Settings → Devices & services** have five buttons on their device page. Legacy YAML setups provide only the media player.

- **Toggle speakers A** and **Toggle speakers B** each toggle one output. Check the SP A and SP B indicators on the receiver. The network API does not report their state. Pressing a button twice can undo the first press.
- **Cycle display brightness** steps through five levels. **Cycle display information** changes the front panel text, for example between the station and song on NET RADIO.
- **Yamaha sleep timer** presses SLEEP once. Watch the front panel for 120, 90, 60, 30 minutes or Off. When the timer is active, the first press may show its current setting. Press again while it is displayed to change it.

### FM and AM

On the receiver device page, choose **Radio band** to recall FM or AM, or enter a frequency in **FM frequency** (MHz) or **AM frequency** (kHz). The receiver must be on. Setting a frequency selects Tuner. The two values show the last frequency for each band, including while another input plays. The receiver supplies the regional limits and steps. Next and previous still change presets.

For automations, use the standard `number.set_value` and `select.select_option` actions with the entities on your device. The media player also accepts these `media_player.play_media` values.

| media_content_type | media_content_id | Effect |
| --- | --- | --- |
| `fm` | `"99.1"` | Select 99.1 MHz |
| `am` | `"1089"` | Select 1089 kHz |
| `band` | `"FM"` or `"AM"` | Recall that band |
| `tuning_step` | `"up"` or `"down"` | Move one step on the active Tuner band |
| `preset` | `"3"` | Play preset 3 on the Tuner input |

### Home Assistant media, direct radio and announcements

With Media Source enabled, open **Browse media**. On Server or Net Radio, open the **Home Assistant** folder alongside the receiver menu. On other inputs, the library opens directly. Playback automatically selects Server. To play an HTTP radio stream without YCast, replace the example URL and entity ID below.

```yaml
action: media_player.play_media
target:
  entity_id: media_player.yamaha_r_n301
data:
  media_content_type: music
  media_content_id: "http://radio.example.org/live.mp3"
  extra:
    title: "My radio"
```

The Yamaha fetches the audio itself. Use a direct HTTP stream or an accessible Home Assistant internal HTTP URL. HTTPS, playlist files and transcoding are unsupported. Use MP3, FLAC, WAV or compatible M4A. For a stream without a file extension, the default is MP3. Optional `extra` fields include `mime_type`, `artist`, `album` and `thumb` (cover URL).

Use **TTS → Speak** with the Yamaha as the target media player, or set `announce: true` in the data of a short audio action. With network standby available, an announcement can wake the receiver and return it to standby afterwards. The integration checks the Server input and volume before playback. Home Assistant TTS messages get three seconds of silence at the start using FFmpeg. The receiver needs a direct connection to a temporary TCP port on the Home Assistant host for these messages.

Set announcement volume in the integration options (default 30%, 0 keeps the current level). Mute is left unchanged. The previous volume is restored unless you adjusted it during playback. After the clip ends, the integration checks for a manual input change before attempting to restore the previous input. The limit is five minutes. A previously playing pushed stream restarts from the beginning. Resuming a specific position, a native Server track or an external AirPlay or Spotify session is not guaranteed. Stop or change input to cancel automatic restoration.

### Network settings and diagnostics

**Network standby** and **Network name** appear in the device configuration for UI setups. Turning network standby off can prevent Home Assistant from switching the receiver back on over the network. A name change can also affect hostname-based connections.

Download diagnostics from the integration entry to check firmware, update status, MAC filter mode, volume event readiness and regional tuner limits. The report excludes network names, IP and MAC addresses, serial numbers and playback URLs. An update status of `Unavailable` does not establish whether the installed version is current.

## NET RADIO After the vTuner Shutdown

The receiver's built-in internet radio used the vTuner service, which no longer serves the R-N301. You can bring it back with [YCast](https://github.com/milaq/YCast), a self-hosted vTuner replacement that lists stations from the [Radio Browser](https://www.radio-browser.info/) directory. This was tested with an R-N301 (firmware 1.13/0.05):

1. Install the YCast app: add the repository `https://github.com/casperklein/homeassistant-addons` under **Settings → Add-ons → Add-on Store → ⋮ → Repositories**, then install and start **YCast**. It listens on port 80 of your Home Assistant host.
2. Point `radioyamaha.vtuner.com` and `radioyamaha2.vtuner.com` to your Home Assistant host's IP address in the DNS server **the receiver uses**. Check the receiver's network settings: if it uses another DNS server than your router (for example a Pi-hole or a domain controller), add the records there.
3. Select the NET RADIO input. The receiver's menu, the remote and the Home Assistant media browser now show **Radiobrowser** (by genre, country, language and popularity) and **My Stations**.

Notes:
- The receiver cannot play HTTPS streams. Stations that only offer HTTPS (or redirect HTTP to HTTPS) are skipped, and the receiver plays the next working station in the list instead.
- Radio Browser lists change over time. Stations are found again by name, but a station that is removed from Radio Browser can no longer be played. For automations it is simplest to add your stations as YCast bookmarks, which show directly under **My Stations**. In the YCast app options, bookmarks look like this:

  ```yaml
  bookmarks:
    - "Vikerraadio: http://icecast.err.ee/vikerraadiokorge.mp3"
    - "Raadio 2: http://icecast.err.ee/raadio2korge.mp3"
  ```


When using the UI configuration flow, you can set:
- **Host**: IP address of your Yamaha R-N301 (required, can be changed later)
- **Name**: Custom name for the device (optional, defaults to "Yamaha R-N301", can be changed later)

**Changing Configuration Later:**
If the receiver gets a new IP address, Home Assistant normally picks it up automatically through discovery. You can also modify the IP address and device name anytime through:
1. Go to **Settings** → **Devices & Services**
2. Find your Yamaha R-N301 integration
3. Click **Configure**
4. Update IP address and/or name
5. The integration will automatically reload with new settings

## Supported Models

This integration is developed for the Yamaha R-N301 but might work with other Yamaha receivers with similar XML control APIs.

## Compatibility

- **Home Assistant**: 2024.11.0 or later (tested with 2026.10 and 2026.12)
- **Network**: Receiver must be accessible via HTTP on your local network

## Recent Updates

### Version 1.8.0 - Net Radio, announcements and receiver controls
- Added Net Radio bookmark shortcuts to Browse media and standard Play, Stop, Next and Previous controls.
- Added announcement volume, wake-up from network standby and a silent lead-in for Home Assistant TTS.
- Fixed resuming NET RADIO after an announcement when the receiver returns to the menu and ignores Play. The integration checks the previous folder or YCast bookmarks for the station name.
- Added [FM and AM controls](#fm-and-am), including regional frequency steps. Corrected AM frequency display.
- Added [media library playback, direct radio and announcements](#home-assistant-media-direct-radio-and-announcements) through AVTransport.
- Added [network settings and diagnostics](#network-settings-and-diagnostics) and English and Estonian entity names.
- When Home Assistant detects that the receiver has left standby, it requests a fresh subscription, even during a retry delay.
- The media player now receives [volume and mute changes](docs/api-reference.md#volume-and-mute-events) directly from the receiver between polls. If the receiver cannot reach Home Assistant on the local network, regular polling continues.
- When a poll detects a missing volume or mute update, the player allows two seconds for late notifications before replacing the subscription.

### Version 1.7.0 - Remote buttons
- Added [five remote buttons](#remote-buttons) for receivers set up through the UI.
- The sleep button controls the receiver’s built-in timer.

### Version 1.6.2 - Home Assistant Compatibility
- Removed the deprecated `CONN_CLASS_LOCAL_POLL` constant to prevent a warning in Home Assistant and prepare for its removal in Core 2027.5.0. Thanks @or70 (#11).

### Version 1.6.1 - Device Info
- **IMPROVED**: The device page shows the receiver's firmware version and serial number (thanks @Neubda, #10)
- **CODE**: Unused setup code was removed (thanks @Neubda, #9)
- **DOCS**: The README credits the component this integration started from

[Earlier versions and changes](CHANGELOG.md)

## Troubleshooting

**Connection Issues:**
- Ensure your receiver is on the same network as Home Assistant
- Check that the IP address is correct and accessible
- Verify the receiver's network settings are properly configured

**A Command Fails With a Message:**
- "The receiver is in standby": turn the receiver on first. Volume, mute, playback and browsing need it on.
- "Cannot reach the receiver": check that the receiver is connected and its IP address is correct.
- "The receiver does not accept this value": the receiver refused the value, for example an input it does not have.

**Setup Problems:**
- Try restarting Home Assistant after installation
- Check the Home Assistant logs for error messages
- Ensure no firewall is blocking HTTP requests to the receiver

## Contributing

Contributions are welcome! Please:
1. Fork the repository
2. Create a feature branch
3. Make your changes and run the tests (`pip install -r requirements_test.txt && pytest`)
4. Submit a pull request

## Credits

This integration started in 2024 from the R-N301 component by Daniel Bowman ([vrih/homeassistant-rn301](https://github.com/vrih/homeassistant-rn301)), in the version extended by noam148 and Janusz Jablonski ([yanoosh/homeassistant-rn301](https://github.com/yanoosh/homeassistant-rn301)).

## License

This project is licensed under the MIT License - see the [LICENSE](LICENSE) file for details.

## Disclaimer

This integration is not officially affiliated with Yamaha Corporation and is a community-driven project. Use at your own risk.
