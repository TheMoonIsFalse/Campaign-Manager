# Campaign Tools

**Campaign Vault** keeps your campaigns, session notes, NPCs, plot hooks and printouts.
**PDF Extractor** turns rulebook PDFs into searchable text the Vault can use.

Both run only on your own Linux computer. No account or internet connection is needed after the first setup.
The one AI feature, turning recordings into text, is optional and also runs on your computer.

> **Privacy:** the database and backups are not encrypted and contain your DM secrets and book text.
> Never commit them, or any copyrighted PDF, to a public repository.

## Install and start

You need Python 3.10 or newer. On Ubuntu or Debian:

```bash
sudo apt install git python3 python3-venv tesseract-ocr
```

`tesseract-ocr` is optional. It reads scanned pages.

```bash
git clone https://github.com/TheMoonIsFalse/Campaign-Manager.git
```

```bash
cd Campaign-Manager && ./campaign-tools
```

The first start takes a minute. Your browser then opens at `http://127.0.0.1:8765/`. To add an icon to your applications menu:

```bash
./install-launcher.sh
```

Close the terminal window, or press Ctrl+C in it, to stop. Starting twice just shows the copy already running.

To run the extractor on its own: `./campaign-tools extractor`. From the command line:
`./campaign-tools extractor extract book.pdf -o output-folder`.

## Everyday use

| To do this | Go to |
|---|---|
| Plan the next session | Plan next session, on the campaign page |
| Keep a huge paste or text file | Notes, New note |
| Turn a session recording into text | Recordings |
| Add a rulebook PDF | Import PDFs, then Review, then Review and add to library |
| Add packages you already have | Reference library, Add books |
| Print a session packet or player recap | Open the session, or Print and export |
| Use book text in a campaign | Open a search result, then Copy into a campaign |
| Move one campaign to another computer | Export this campaign, then Bring in a campaign |
| Back up everything | Backups |

**What players can see:** player documents contain only a record's name and its "For players" box, and only if
"Players may see this" is ticked. Everything is hidden until you tick it.

**Importing a book twice:** by default the second copy is skipped. You can choose to replace the old one or keep both.

## Session recordings

> **Privacy:** ask everyone at the table before recording. Audio and transcripts stay on this computer, unencrypted.

1. Open **Recordings** and press **Download and set up**. This is a 580 MB download, done once.
2. Add your audio file, pick its session, and type how many people talk (you included). MP3, M4A, WAV, OGG, FLAC and most others work.
3. When it is done, open the recording and name each speaker. Press a time to hear that voice.
4. Leave the app open while it works. You can pause, close it, and carry on later without losing anything.

- It needs about 1 GB of free memory while working. In testing on 4 processor cores, one hour of audio took about 13 minutes:
  9 for the text and 4 for the speakers.
- Names are often misheard. **Fix a misheard name everywhere** corrects one across the whole transcript.
- Speaker labels are a good first draft, not proof. Short replies, similar voices and people talking at once cause mistakes.
  Press **Change** beside a line to correct it.
- Typing the right number of people helps a lot. **Wrong number of people?** tries another number in seconds and keeps your names.
- To tell voices apart, the app stores a description of each voice in `~/CampaignTools/voices`. It is never backed up
  or matched against other recordings, and is deleted with the audio.
- Transcripts have their own group in search and are never mixed into your campaign notes unless you press **Save as a note**.
- To remove the speech model, close the app and delete `~/CampaignTools/speech`.

Speech model: [Parakeet TDT 0.6B v3](https://huggingface.co/nvidia/parakeet-tdt-0.6b-v3) by NVIDIA, CC BY 4.0, converted by
[sherpa-onnx](https://github.com/k2-fsa/sherpa-onnx), Apache 2.0. Speaker labels:
[pyannote segmentation 3.0](https://huggingface.co/pyannote/segmentation-3.0) by CNRS, MIT, and CAM++ from
[3D-Speaker](https://github.com/modelscope/3D-Speaker), Apache 2.0. None of these are included in this repository.

## Badly made PDFs

Some PDFs look fine on screen but store letters wrongly. Each page is tried three ways: the layout reader, a simpler
reader, then OCR. Anything still unreadable is skipped, and the rest of the book carries on.

- A letter lost inside a word or number shows as `[?]`, so a wrong number never looks right. Check it against the PDF.
- Lines and pages that are only gibberish are left out. The extraction report says how many, and on which pages.
- Installing `tesseract-ocr` makes the biggest difference: it can often read pages nothing else can.
- To keep the gibberish instead, untick "Skip letters and lines that cannot be read" under More details and options.

## Where things are kept

Everything is in `~/CampaignTools` (change it with `--home` or `CAMPAIGN_TOOLS_HOME`):

| Folder | Contents |
|---|---|
| `vault/` | database, attachments, session audio, exported documents, reference packages |
| `voices/` | voice descriptions for speaker labels. Not in backups |
| `speech/` | the optional speech models. Not in backups; download it again |
| `extractor/` | uploaded PDFs, extracted packages, one log per PDF. **Not in backups**; books added to the library are |
| `backups/` | backup zips |
| `logs/app.log` | problems |
| `vault-before-restore-...` | your data from before a restore. Delete it once you are happy |

## Restore on another computer

Install as above, open Backups, and choose the zip under "Restore from a file". Or, without the browser:

```bash
./campaign-tools restore campaign-backup.zip ~/CampaignTools-restored
```

```bash
./campaign-tools --home ~/CampaignTools-restored
```

## Known limits

- The heading shown above a search result is worked out from text size and is occasionally wrong. The page number is reliable.
- Two-column pages are read in order. Three columns, sidebars and complex tables may come out jumbled; check the preview.
- Pasted text is limited to 256 MB per save, audio to 20 GB and other uploads to 2 GB. For larger backups use the `restore` command.
- A very long related note is shortened in the printed DM packet. The app always keeps all of it.
- One user on one computer. It is not built to be put on a network.
- There is no AI helper that reads or writes notes yet.

## Development

```bash
python3 -m venv .venv && .venv/bin/pip install -e '.[dev]' && .venv/bin/pytest
```

Database changes: append to `MIGRATIONS` in `src/campaign_vault/db.py` and never edit an existing entry. The app copies
the database before upgrading it. See also [the package format](docs/PACKAGE_FORMAT.md) and [project status](docs/STATUS.md).
