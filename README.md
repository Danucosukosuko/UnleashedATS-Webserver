<p align="center">
  <img src="docs/unleashedats-logo.svg" alt="UnleashedATS logo" width="120">
</p>

<h1 align="center">UnleashedATS Webserver</h1>

<p align="center">
  Share your ATS-Mini with the world: live audio, RDS and remote tuning in an FM-DX style web page.
</p>

<p align="center">
  <img src="docs/remote-preview.png" alt="The remote page served by UnleashedATS Webserver" width="100%">
</p>

UnleashedATS Webserver is the PC companion of [UnleashedATS](https://github.com/Danucosukosuko/UnleashedATS),
the custom firmware for the ATS-Mini receiver. It runs on the computer the receiver is plugged into and:

* reads **everything the receiver knows over USB**: frequency, signal, stereo, PS, PI, PTY, RadioText,
  TP/TA, the AF list, the EON networks and the station named by the downloaded country list;
* takes the **audio from the line input you choose** and streams it to every browser that presses *Play*;
* serves the **same `/remote` page as the firmware**, with signal history, presets, RDS logger and recording,
  on the **port you configure**, on your network or on the internet;
* lets anyone tune, or only those with the **control password** while everyone else listens.

## What you need

* An ATS-Mini running **UnleashedATS v1.00 or later**, with *Settings → USB Port → Ad hoc*.
* A USB cable to the PC, and an audio cable from the receiver's **headphone output** to a **line input** of
  the PC (a USB sound card works fine).
* Python 3.10 or later.

## Install and set up

```shell
git clone https://github.com/Danucosukosuko/UnleashedATS-Webserver
cd UnleashedATS-Webserver
pip install -r requirements.txt
python unleashedats_webserver.py --setup
```

The setup lists your audio inputs and serial ports, and asks for:

| Setting | Default | |
|---|---|---|
| Audio input | system default | The input the receiver is plugged into |
| Serial port | `auto` | `auto` finds the ESP32-S3 of the receiver |
| Web port | `8073` | Open it on your router to listen from the internet |
| Listen address | `0.0.0.0` | Every network of the PC |
| Server name | `My ATS-Mini` | Shown at the top of the page |
| Audio sample rate | `24000` | 16000 saves bandwidth, 48000 sounds best |
| Control password | empty | Empty lets anyone tune; set one to keep listeners listen-only |

Everything is stored in `config.json`, which you can also edit by hand (see `config.example.json`).

## Run

```shell
python unleashedats_webserver.py
```

Open `http://localhost:8073/remote`, press **Play**, and tune away. Other options:

```shell
python unleashedats_webserver.py --list       # audio inputs and serial ports
python unleashedats_webserver.py --port 8080  # another port, this time only
python unleashedats_webserver.py --no-audio   # control and RDS only
```

## Bandwidth and latency

Audio travels as 16-bit PCM: about 48 KB/s per listener at 24 kHz, 32 KB/s at 16 kHz. Each browser keeps
about a third of a second of audio in hand against network hiccups.

## Recording

**Record** on the page writes the incoming audio to `recordings/recording-<date>-<time>.wav` on the PC.

## How it talks to the receiver

Over USB, the companion sends the UnleashedATS ad hoc commands: `J` for the JSON status monitor, `F` to tune
any frequency, `R`/`r` to step, `G`/`g` to seek, `V`/`v` for volume, `M` for the mode, `X` for DX Mode and
`Z` for mono. The page in `web/remote.html` is a copy of the firmware's `ats-mini/web/remote.html`.

## License

[GNU General Public License v3.0](LICENSE), like UnleashedATS.
