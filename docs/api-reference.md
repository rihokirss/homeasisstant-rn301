# Yamaha R-N301 API Reference

The XML control API of the Yamaha R-N301 network receiver, as the Home Assistant integration uses it. The protocol was checked against an R-N301 with firmware 1.13/0.05 in October and December 2026. Other Yamaha network receivers of the same generation use the same API, but their inputs and details may differ.

## Table of Contents

- [API Overview](#api-overview)
- [Volume and mute events](#volume-and-mute-events)
- [Responses and Errors](#responses-and-errors)
- [System](#system)
- [Main Zone](#main-zone)
- [Input Status and Playback](#input-status-and-playback)
- [Browsing Lists (SERVER and NET RADIO)](#browsing-lists-server-and-net-radio)
- [Tuner](#tuner)
- [Examples](#examples)
- [How the Integration Uses the API](#how-the-integration-uses-the-api)

## API Overview

The Yamaha XML control API accepts HTTP POSTs on port 80 without authentication. UPnP event subscriptions use a separate endpoint on port 8080.
```
http://{receiver_ip}/YamahaRemoteControl/ctrl
```

```xml
<YAMAHA_AV cmd="GET|PUT">
  <!-- Command -->
</YAMAHA_AV>
```

- `GET` reads a value: the element to read holds `GetParam`.
- `PUT` sends a command or sets a value.

The R-N301 has no `desc.xml` file that lists its commands (the request returns 404). Its UPnP description at `http://{receiver_ip}:8080/MediaRenderer/desc.xml` names the control URL and holds the serial number, which is the same as the `System_ID` below.

## Volume and mute events

The player subscribes only to the UPnP RenderingControl service. It uses the existing Home Assistant HTTP client and a small local listener. The [rn301 GENA research](https://github.com/gdelaunay/rn301/blob/main/rn301/gena.py) informed the protocol tests. No external GENA client is required.

The receiver advertises its services at `http://{receiver_ip}:8080/MediaRenderer/desc.xml`. For the initial subscription the player sends the following request with its own local IPv4 address, an OS-assigned TCP port and a random path.

```http
SUBSCRIBE /RenderingControl/evt HTTP/1.1
HOST: {receiver_ip}:8080
CALLBACK: <http://{ha_lan_ip}:{port}/{random_path}>
NT: upnp:event
TIMEOUT: Second-300
```

The response supplies a subscription ID (`SID`) and lifetime. The player renews after 80% of that lifetime, normally 240 seconds, using the SID in place of CALLBACK and NT. It sends UNSUBSCRIBE with the SID when unloading. A failed subscription or renewal leaves polling active and triggers another attempt after 60 seconds. If no initial volume or mute value arrives within 10 seconds, check whether the receiver can reach the callback on the LAN. Do not expose the callback to the internet.

The receiver sends HTTP NOTIFY with `NTS: upnp:propchange`, SID and a sequence number (SEQ). Respond with HTTP 200. The first message (SEQ 0) includes the current master volume and mute state. Subsequent messages contain only changed fields. The outer XML property set holds escaped XML in `LastChange`. After unescaping, a volume-only update looks like this:

```xml
<Event xmlns="urn:schemas-upnp-org:metadata-1-0/RCS/">
  <InstanceID val="0">
    <Volume channel="Master" val="11"/>
  </InstanceID>
</Event>
```

Use only instance 0 and channel Master. Volume ranges from 0 to 100. Mute uses 0 and 1. An omitted field keeps its previous value. Duplicate and older notifications are ignored. A poll already in progress cannot overwrite a more recent event for the same field.

### Waking from standby

A confirmed change from `Standby` to `On` in `Basic_Status` triggers a fresh subscription. This interrupts the normal renewal or retry delay. The previous listener closes before the next one starts. The initial poll and repeated `On` readings do not trigger duplicate subscriptions. A remote control power change is detected on the next poll. A complete off/on cycle between polls can go unnoticed.

### Recovering a lost subscription

The player compares each successful poll with the last notified master volume and mute, independently. Polling updates the player immediately. If a changed field still lacks a notification two seconds later, the player closes the old listener and requests a fresh subscription with a new callback. A volume event alone cannot clear a pending mute discrepancy. The player limits these early replacements to one per 30 seconds. Ordinary subscription failures still use the 60-second retry.

An unchanged receiver can remain silent, so silence alone does not trigger a replacement. Without a change, the next scheduled renewal can detect an expired SID. A change that reverses between polls may also go undetected.

### Checks on firmware 1.13/0.05

- Two concurrent subscriptions received distinct SIDs and initial states. After a six-second subscription expired, renewing it returned HTTP 412 while the other subscription renewed successfully.
- After deliberately cancelling a separate test subscription, a poll detected volume 11 instead of 12. The replacement subscription delivered its initial state 2.13 seconds after detection and reported the subsequent return to 12.
- A short 12-second subscription, renewal with the same SID and unsubscribe all returned HTTP 200.
- With Home Assistant Core 2026.12.2, four direct receiver commands (volume 12 → 11 → 12, mute on → off) produced four matching Home Assistant history entries in under five seconds. The observed command-to-state delays ranged from about 0.26 to 0.36 seconds. These timings include network and processing time and can vary.
- Tests with the A and B keys produced no speaker events in RenderingControl, AVTransport or ConnectionManager. Fresh subscriptions after each press returned identical initial payloads. Both mute and volume changes produced notifications in the same sessions. Speaker selection remains unknown.
- AVTransport describes DLNA playback and ConnectionManager reports protocol and connection data. The integration still polls the Yamaha XML API for power, source, playback and track information, including NET RADIO.

## Responses and Errors

```xml
<YAMAHA_AV rsp="GET|PUT" RC="0">
  <!-- For GET the values read; for PUT the command's elements, empty -->
</YAMAHA_AV>
```

`RC="0"` means that the receiver took the request. The other answers seen on the R-N301:

| Answer | Meaning | Seen for |
|--------|---------|----------|
| HTTP 200, `RC="2"` | The element cannot be read | `GET` of `<System><Power_Control>` or `<Main_Zone><Power_Control>` |
| HTTP 200, `RC="3"` | The value is not accepted | Volume `-5`, an input the receiver does not have, `<Mute>` other than `On`/`Off`, `Jump_Line` past the end of the list, `Direct_Sel` `Line_9`, `<Repeat>` other than `Off`/`One`/`All`, `Preset_Sel` `0`, `Pause` or `Skip` for NET RADIO |
| HTTP 200, `RC="4"` | Not in standby | Volume, mute, `Play_Control` and `List_Control` commands in standby and for about half a second after turning on |
| HTTP 400, empty body | The element does not exist for this zone or input | `<System><Volume>`, `<Main_Zone><Play_Info>`, `<TUNER>` (the element is `<Tuner>`), `Playback` for the Tuner, `Play_Mode` for Spotify and AirPlay |

`RC="0"` does not mean that the receiver acted on the command. It also answers `RC="0"` to:
- `Input_Sel` in standby (the receiver stays in standby)
- Playback commands for an input that is not selected
- `Direct_Sel`, `Jump_Line` and `Cursor` while a list is loading, which it ignores
- `Preset_Sel` with a preset number that has no station stored, or sent within about 0.7 seconds of selecting the Tuner input
- `Play` after `Stop` for SERVER or NET RADIO, which does not start the track or station again

`GET` requests are answered in standby too.

## System

### Configuration

```xml
<YAMAHA_AV cmd="GET"><System><Config>GetParam</Config></System></YAMAHA_AV>
```

```xml
<YAMAHA_AV rsp="GET" RC="0">
  <System>
    <Config>
      <Model_Name>R-N301</Model_Name>
      <System_ID>0E2FCAE3</System_ID>
      <Version>1.13/0.05</Version>
      <Feature_Existence>
        <Main_Zone>1</Main_Zone><Tuner>1</Tuner><Spotify>1</Spotify><Pandora>0</Pandora>
        <SERVER>1</SERVER><NET_RADIO>1</NET_RADIO><AirPlay>1</AirPlay>
      </Feature_Existence>
    </Config>
  </System>
</YAMAHA_AV>
```

`System_ID` is the serial number the receiver announces over SSDP. The integration uses it as the unique ID of the receiver.

### Power

```xml
<YAMAHA_AV cmd="PUT">
  <System>
    <Power_Control>
      <Power>On|Standby</Power>
    </Power_Control>
  </System>
</YAMAHA_AV>
```

`<Main_Zone><Power_Control>` also answers `On` with `RC="0"`. The power state is read from the [basic status](#basic-status).

After `On` the receiver refuses other commands with `RC="4"` for about half a second: in a test, a volume command was refused 0.3 s after turning on and taken 0.6 s after. NET RADIO does not resume the last station after turning on.

### Remote keys

Send one key per PUT. This example toggles speaker output A.

```xml
<YAMAHA_AV cmd="PUT"><System><Misc><Remote_Signal><Receive><Code>7A859A65</Code></Receive></Remote_Signal></Misc></System></YAMAHA_AV>
```

| Key | Code | Observed on R-N301 firmware 1.13/0.05 |
| --- | --- | --- |
| SPEAKERS A | `7A859A65` | SP A changes |
| SPEAKERS B | `7A859B64` | SP B changes |
| DIMMER | `7A8582FD` | Five presses return to the original brightness |
| DISPLAY | `7F01609F` | The displayed text changes during NET RADIO playback |
| SLEEP | `7A8530CF` | Starts the receiver timer. With 30 min active, two presses about 650 ms apart cleared the indicator |

The R-N500 [service manual, page 91](https://www.commentreparer.com/doc/50398/yamaha-r-n500-pdf.pdf#page=91) provided the key table. See [gdelaunay/rn301](https://github.com/gdelaunay/rn301/issues/1) for the network command research and test results. A successful response only acknowledges the request. The tested status queries did not expose speaker selection or the sleep deadline. Avoid automatic retries for remote keys.

## Main Zone

### Basic Status

```xml
<YAMAHA_AV cmd="GET"><Main_Zone><Basic_Status>GetParam</Basic_Status></Main_Zone></YAMAHA_AV>
```

```xml
<YAMAHA_AV rsp="GET" RC="0">
  <Main_Zone>
    <Basic_Status>
      <Power_Control>
        <Power>On</Power>  <!-- On or Standby -->
      </Power_Control>
      <Volume>
        <Lvl><Val>18</Val><Exp>0</Exp><Unit></Unit></Lvl>
        <Mute>Off</Mute>
      </Volume>
      <Input>
        <Input_Sel>NET RADIO</Input_Sel>
        <Input_Sel_Item_Info>
          <Param>NET RADIO</Param>
          <RW>RW</RW>
          <Title></Title>
          <Icon><On>/YamahaRemoteControl/Icons/icon067.png</On><Off></Off></Icon>
          <Src_Name>NET_RADIO</Src_Name>
          <Src_Number>1</Src_Number>
        </Input_Sel_Item_Info>
      </Input>
    </Basic_Status>
  </Main_Zone>
</YAMAHA_AV>
```

### Volume

```xml
<YAMAHA_AV cmd="PUT">
  <Main_Zone>
    <Volume>
      <Lvl><Val>{volume}</Val><Exp>0</Exp><Unit></Unit></Lvl>
    </Volume>
  </Main_Zone>
</YAMAHA_AV>
```

The scale is 0 to 100; the integration multiplies Home Assistant's 0.0–1.0 volume level by 100. Values outside the scale are refused (`-5` was answered with `RC="3"`).

### Mute

```xml
<YAMAHA_AV cmd="PUT">
  <Main_Zone>
    <Volume>
      <Mute>On|Off</Mute>
    </Volume>
  </Main_Zone>
</YAMAHA_AV>
```

Volume and mute go under `<Main_Zone>`: the same commands under `<System>` are answered with HTTP 400.

### Inputs

```xml
<YAMAHA_AV cmd="PUT">
  <Main_Zone>
    <Input>
      <Input_Sel>{input}</Input_Sel>
    </Input>
  </Main_Zone>
</YAMAHA_AV>
```

The receiver lists its inputs with:
```xml
<YAMAHA_AV cmd="GET"><Main_Zone><Input><Input_Sel_Item>GetParam</Input_Sel_Item></Input></Main_Zone></YAMAHA_AV>
```

| `Input_Sel` | Element of the input's own commands (`Src_Name`) | Source in Home Assistant |
|-------------|--------------------------------------------------|--------------------------|
| `Spotify` | `Spotify` | Spotify |
| `NET RADIO` | `NET_RADIO` | Net Radio |
| `SERVER` | `SERVER` | Server |
| `AirPlay` | `AirPlay` | AirPlay |
| `TUNER` | `Tuner` | Tuner |
| `CD`, `OPTICAL`, `COAXIAL`, `LINE1`, `LINE2`, `LINE3` | none | CD, Optical, Coaxial, Line 1–3 |

An input name the receiver does not have is answered with `RC="3"`. When you switch to NET RADIO, its menu returns to the top level and the last station does not start again.

## Input Status and Playback

### Play Info

Each input has its own status. There is no `<Main_Zone><Play_Info>` (HTTP 400).

```xml
<YAMAHA_AV cmd="GET"><{Src_Name}><Play_Info>GetParam</Play_Info></{Src_Name}></YAMAHA_AV>
```

All inputs answer with `Feature_Availability` (`Ready` or `Not Ready`). The other fields:

| Input | Fields |
|-------|--------|
| `SERVER` | `Playback_Info`, `Play_Mode` (`Repeat`, `Shuffle`), `Play_Time` (seconds), `Meta_Info` (`Artist`, `Album`, `Song`), `Album_ART` |
| `NET_RADIO` | `Playback_Info`, `Play_Time`, `Meta_Info` (`Station`, `Album`, `Song`), `Album_ART` |
| `Spotify` | `Playback_Info`, `Meta_Info` (`Artist`, `Album`, `Track`), `Input_Logo` |
| `AirPlay` | `Playback_Info`, `Play_Time`, `Meta_Info` (`Artist`, `Album`, `Song`), `Input_Logo` |
| `Tuner` | `Search_Mode`, `Preset/Preset_Sel`, `Tuning` (`Band`, `Freq`), `FM_Mode`, `Signal_Info` (`Tuned`, `Stereo`), `Meta_Info` (`Program_Type`, `Program_Service`, `Radio_Text_A`, `Radio_Text_B`, `Clock_Time`) |

- `Playback_Info` is `Play`, `Pause` or `Stop`.
- For NET RADIO, `Song` is usually "Artist - Title" as the station sends it.
- **Encoding:** The receiver reads the song title a station sends in UTF-8 as Latin-1 and encodes it again. "Päev" arrives as the UTF-8 bytes of "PÃ¤ev" (`P\xc3\x83\xc2\xa4ev`). The names in lists (`Txt`) are correct UTF-8.
- `Album_ART` points to an image in Yamaha's own YMF format (`<Format>YMF</Format>`), which a browser cannot show.

NET RADIO example:
```xml
<YAMAHA_AV rsp="GET" RC="0">
  <NET_RADIO>
    <Play_Info>
      <Feature_Availability>Ready</Feature_Availability>
      <Playback_Info>Play</Playback_Info>
      <Play_Time>236</Play_Time>
      <Meta_Info>
        <Station>Raadio 2</Station>
        <Album></Album>
        <Song>BECK - Run Away</Song>
      </Meta_Info>
      <Album_ART><URL></URL><ID>4</ID><Format>YMF</Format></Album_ART>
    </Play_Info>
  </NET_RADIO>
</YAMAHA_AV>
```

### Playback

```xml
<YAMAHA_AV cmd="PUT">
  <{Src_Name}>
    <Play_Control>
      <Playback>Play|Pause|Stop|Skip Fwd|Skip Rev</Playback>
    </Play_Control>
  </{Src_Name}>
</YAMAHA_AV>
```

```xml
<!-- Shuffle and repeat: SERVER only -->
<YAMAHA_AV cmd="PUT">
  <SERVER>
    <Play_Control>
      <Play_Mode>
        <Shuffle>On|Off</Shuffle>
        <Repeat>Off|One|All</Repeat>
      </Play_Mode>
    </Play_Control>
  </SERVER>
</YAMAHA_AV>
```

| Input | `Play` | `Pause` | `Stop` | `Skip Fwd`, `Skip Rev` | `Play_Mode` |
|-------|--------|---------|--------|------------------------|-------------|
| `SERVER` | Yes, after `Pause` | Yes | Yes | Yes | Yes |
| `Spotify` | Taken | Taken | Taken | Taken | HTTP 400 |
| `AirPlay` | Taken | Taken | Taken | Taken | HTTP 400 |
| `NET_RADIO` | Taken | `RC="3"` | Yes | `RC="3"` | HTTP 400 |
| `Tuner` | HTTP 400 | HTTP 400 | HTTP 400 | HTTP 400 | HTTP 400 |

- "Taken": answered with `RC="0"`. The effect could not be checked because nothing was playing over Spotify or AirPlay during the test.
- After `Stop`, `Play` does not start a SERVER track or NET RADIO station again, although it is answered with `RC="0"`: select it in the list again.
- For about 0.1 seconds after taking `Stop`, and sometimes `Pause` or `Play`, `Play_Info` still reports the old state and song.
- A NET RADIO station or SERVER track starts playing when it is selected with `Direct_Sel` (see below), so `Play` is not needed after it.
- The Tuner is controlled with [presets](#tuner).

## Browsing Lists (SERVER and NET RADIO)

The SERVER and NET RADIO inputs have a menu of lists. The receiver keeps one menu position per input, and the receiver's own display shows it too.

### Reading the List Shown

```xml
<YAMAHA_AV cmd="GET"><NET_RADIO><List_Info>GetParam</List_Info></NET_RADIO></YAMAHA_AV>
```

```xml
<YAMAHA_AV rsp="GET" RC="0">
  <NET_RADIO>
    <List_Info>
      <Menu_Status>Ready</Menu_Status>  <!-- Busy while the list loads -->
      <Menu_Layer>1</Menu_Layer>        <!-- 1 is the top level -->
      <Menu_Name>NET RADIO</Menu_Name>
      <Current_List>
        <Line_1><Txt>Radiobrowser</Txt><Attribute>Container</Attribute></Line_1>
        <Line_2><Txt>My Stations</Txt><Attribute>Container</Attribute></Line_2>
        <Line_3><Txt></Txt><Attribute>Unselectable</Attribute></Line_3>
        <!-- ... always up to Line_8 -->
      </Current_List>
      <Cursor_Position>
        <Current_Line>1</Current_Line>
        <Max_Line>2</Max_Line>
      </Cursor_Position>
    </List_Info>
  </NET_RADIO>
</YAMAHA_AV>
```

- **Pages:** `Current_List` holds one page of 8 lines, always numbered `Line_1` to `Line_8`. The page shown is the one that holds `Current_Line`, so line `n` of the page is line `(Current_Line - 1) // 8 * 8 + n` of the list. `Max_Line` is the length of the list.
- **Attributes:** `Container` is a folder, `Item` a station or track, and `Unselectable` an empty line that fills the page.
- **Escaping:** The receiver escapes `&` twice in `Txt` (`&amp;amp;`).
- **In standby:** `List_Info` is answered, `List_Control` is refused with `RC="4"`.

### Moving in the List

```xml
<!-- Select line 1-8 of the page shown: open a folder, or play a station or track -->
<YAMAHA_AV cmd="PUT"><NET_RADIO><List_Control><Direct_Sel>Line_{1-8}</Direct_Sel></List_Control></NET_RADIO></YAMAHA_AV>

<!-- Show the page that holds line n of the list (1 to Max_Line) -->
<YAMAHA_AV cmd="PUT"><NET_RADIO><List_Control><Jump_Line>{n}</Jump_Line></List_Control></NET_RADIO></YAMAHA_AV>

<!-- Previous or next page -->
<YAMAHA_AV cmd="PUT"><NET_RADIO><List_Control><Page>Up|Down</Page></List_Control></NET_RADIO></YAMAHA_AV>

<!-- One level up (also answered with RC="0" at the top level) -->
<YAMAHA_AV cmd="PUT"><NET_RADIO><List_Control><Cursor>Return</Cursor></List_Control></NET_RADIO></YAMAHA_AV>
```

The same commands work with `<SERVER>`.

### Timing

- **Loading:** After each `Direct_Sel` or `Jump_Line`, the list is `Busy` while it loads. For NET RADIO this takes 0.4–1 s per page. A media server that is waking up can take several seconds.
- **Ignored commands:** The receiver ignores selections while the list is busy, but still answers them with `RC="0"`.
- **Stale page:** Right after a `Jump_Line`, `List_Info` may still report the old page as `Ready` before it turns `Busy`.
- **Lost jumps:** Now and then the receiver ignores a `Jump_Line`.

So after a command, read `List_Info` until it is `Ready` and shows the page you wanted, and send a `Jump_Line` again if it does not.

### SERVER Menu

The levels below the server depend on the media server software. With the server used for testing:

| Layer | Content | Example |
|-------|---------|---------|
| 1 | Media servers | `ketas` |
| 2 | Media types | `Music`, `Photo`, `Video` |
| 3 | Categories | `By Folder`, `All music`, `Playlist`, `Smart Playlist`, `By Album`, `By Artist`, `By Genre`, `Artist/Album` |
| 4+ | Folders, artists, albums, then tracks (`Item`) | `By Folder` → `Albums` → an album → `CD1` → tracks |

### NET RADIO Menu

Use NET_RADIO Play_Control Playback Stop to stop streaming. Play may succeed without starting playback. For Play after Stop, reselect the station with List_Control Direct_Sel. For Next and Previous, navigate to My Stations / Bookmarks, match the current station by name and select the adjacent item, wrapping at either end. These are YCast entries. The receiver input remains NET RADIO.

The receiver loads the NET RADIO menu from `radioyamaha.vtuner.com` and `radioyamaha2.vtuner.com`. vTuner no longer serves the R-N301, but [YCast](https://github.com/milaq/YCast) can take its place (see the README).

With YCast the top level is:
- **Radiobrowser**, with `Genres`, `Countries`, `Languages` and `Most Popular`
- **My Stations**, with the bookmarks from the YCast settings in a `Bookmarks` folder

The receiver cannot play HTTPS streams: it skips such a station and plays the next station in the list instead.

## DLNA playback

The receiver exposes AVTransport on port 8080 at `/AVTransport/ctrl`. Set the YNC input to SERVER first. Send SOAP actions under `urn:schemas-upnp-org:service:AVTransport:1` with `InstanceID` 0. Send `SetAVTransportURI` with the HTTP URI and escaped DIDL-Lite metadata, then `Play` at speed 1. Use `DLNA.ORG_OP=00` for MP3, FLAC and WAV and `01` for MP4. See the [R-N301 playback research](https://github.com/gdelaunay/rn301/blob/main/docs/DLNA_PUSH.md).

During a push the player uses AVTransport Play, Pause, Stop and GetTransportInfo. Native Server browsing still uses Yamaha Play_Control. The player polls short announcements every half second for up to five minutes. Volume and mute retain their separate RenderingControl subscription.

On an R-N301 running 1.13/0.05, a pushed MP3 with a PNG cover retained its `upnp:albumArtURI` in both GetMediaInfo and GetPositionInfo, even after Stop. The YNC SERVER Album_ART URL stayed empty. Only use the cover for the active track. Home Assistant can fetch the image from the supplied URL independently of the receiver.

Returning to NET RADIO after a push can leave playback stopped even after a successful Play response. When the station was playing before the announcement, check Play_Info and reselect the station by name from the previous folder or My Stations / Bookmarks. Switching away from Tuner and back to NET RADIO resumed playback directly in a separate test.

## Network settings

The read paths below returned RC 0 on firmware 1.13/0.05. Use GetParam as the leaf value.

| Path under System/Misc | Value |
| --- | --- |
| Network/Network_Standby | On or Off, also used for PUT |
| Network/Network_Name | Receiver name, also used for PUT |
| Network/MAC_Address_Filter | Read only the Mode field for diagnostics |
| Update/Yamaha_Network_Site/Status | Read only, observed Unavailable |

## Tuner

Read `Tuner/Config/Range_and_Step` for the Min, Max and Step of each band. The tested receiver reported 87.50–108.00 MHz in 0.05 MHz steps and 531–1611 kHz in 9 kHz steps. `Tuner/Play_Info/Tuning` supplies Band and Freq/Current, Freq/FM and Freq/AM. Compute steps locally, wrapping at the limits. The following absolute commands follow the [YNC command table](https://github.com/gdelaunay/rn301/blob/main/docs/YNC_COMMANDS.md).

```xml
<YAMAHA_AV cmd="PUT"><Tuner><Play_Control><Tuning><Band>FM</Band></Tuning></Play_Control></Tuner></YAMAHA_AV>
<YAMAHA_AV cmd="PUT"><Tuner><Play_Control><Tuning><Freq><FM><Val>9910</Val><Exp>2</Exp><Unit>MHz</Unit></FM></Freq></Tuning></Play_Control></Tuner></YAMAHA_AV>
<YAMAHA_AV cmd="PUT"><Tuner><Play_Control><Tuning><Freq><AM><Val>1089</Val><Exp>0</Exp><Unit>kHz</Unit></AM></Freq></Tuning></Play_Control></Tuner></YAMAHA_AV>
```

The input is `TUNER`, but its element is `<Tuner>`.

```xml
<!-- Stored presets -->
<YAMAHA_AV cmd="GET"><Tuner><Play_Control><Preset><Preset_Sel_Item>GetParam</Preset_Sel_Item></Preset></Play_Control></Tuner></YAMAHA_AV>

<!-- Select a preset -->
<YAMAHA_AV cmd="PUT"><Tuner><Play_Control><Preset><Preset_Sel>{n}</Preset_Sel></Preset></Play_Control></Tuner></YAMAHA_AV>
```

`Preset_Sel_Item` lists `No Preset` and then each stored preset, for example `<Param>2</Param>` with the title `2 : FM 97.80 MHz`.
- `Preset_Sel` `0` is refused with `RC="3"`.
- A number with no stored preset is answered with `RC="0"`, but the preset does not change.
- For about 0.7 seconds after the Tuner input is selected, `Preset_Sel` is answered with `RC="0"` but ignored. NET RADIO list commands work right after switching.
- When a frequency is tuned by hand, `Play_Info` shows `<Search_Mode>Tuning</Search_Mode>` and `Preset_Sel` keeps the last preset.

The frequency is `Val` × 10^-`Exp` in `Unit`: `<Val>9780</Val><Exp>2</Exp><Unit>MHz</Unit>` is 97.80 MHz. The Tuner has no `Playback` commands (HTTP 400).

## Examples

### Turn On and Play Spotify

```xml
<YAMAHA_AV cmd="PUT"><System><Power_Control><Power>On</Power></Power_Control></System></YAMAHA_AV>
<!-- Commands are refused with RC="4" for about half a second: send again until RC="0" -->
<YAMAHA_AV cmd="PUT"><Main_Zone><Input><Input_Sel>Spotify</Input_Sel></Input></Main_Zone></YAMAHA_AV>
<YAMAHA_AV cmd="PUT"><Spotify><Play_Control><Playback>Play</Playback></Play_Control></Spotify></YAMAHA_AV>
```

### Play a YCast Bookmark

```xml
<YAMAHA_AV cmd="PUT"><Main_Zone><Input><Input_Sel>NET RADIO</Input_Sel></Input></Main_Zone></YAMAHA_AV>
<!-- The menu is at the top level after switching input; wait until List_Info is Ready -->
<YAMAHA_AV cmd="PUT"><NET_RADIO><List_Control><Direct_Sel>Line_2</Direct_Sel></List_Control></NET_RADIO></YAMAHA_AV>  <!-- My Stations -->
<!-- Wait until Ready -->
<YAMAHA_AV cmd="PUT"><NET_RADIO><List_Control><Direct_Sel>Line_1</Direct_Sel></List_Control></NET_RADIO></YAMAHA_AV>  <!-- Bookmarks -->
<!-- Wait until Ready -->
<YAMAHA_AV cmd="PUT"><NET_RADIO><List_Control><Direct_Sel>Line_2</Direct_Sel></List_Control></NET_RADIO></YAMAHA_AV>  <!-- The second station; it starts playing -->
```

The station name appears in `Play_Info` after 2–3 seconds.

## How the Integration Uses the API

- **Volume and mute:** [RenderingControl events](#volume-and-mute-events) update these fields between polls.
- **Polling:** Every 10 seconds (Home Assistant's default for media players), the integration reads the basic status, and the input's `Play_Info` when the receiver is on.
- **Unreachable receiver:** Requests time out after 5 seconds. After 3 failed polls in a row, the entity becomes unavailable.
- **Failed commands:** When the receiver does not take a command (it cannot be reached, HTTP 400, or an `RC` other than `0`), the action in Home Assistant fails with a message such as "The receiver is in standby".
- **Play, Pause and Stop:** After these commands, the integration waits up to 1 second until `Play_Info` reports the new state, so the state shown right after is current.
- **Play after Stop:** For SERVER, Play after Stop selects the track that played last again. The integration looks for it by name in the folder it was played from in Home Assistant, or else in the list the receiver shows, where the menu stays after a track is selected on the receiver.
- **Tuner presets:** Next and previous step through the stored presets from `Preset_Sel_Item`, starting from the preset in the Tuner's `Play_Info`. Within 1 second of selecting the Tuner, the integration waits before selecting a preset.
- **After turning on:** For 3 seconds after the integration turns the receiver on, commands refused with `RC="4"` are sent again every 0.2 seconds. So an automation can turn the receiver on and set the volume right after.
- **Encoding:** Media information that was read as Latin-1 like this is turned back into the original text. Correct text is left as it is.
- **Lists:** While a list loads, `List_Info` is read every 0.15 seconds, for at most 10 seconds. A `Jump_Line` the receiver has not acted on is sent again after 2 seconds.
- **Saved lists:** Lists read for the media browser are kept, also across restarts. A list older than 10 minutes is read again in the background when it is opened.
- **Security:** The API has no authentication, so the receiver should only be reachable on the local network.

See [recent updates](../README.md#recent-updates) and [earlier changes](../CHANGELOG.md).
