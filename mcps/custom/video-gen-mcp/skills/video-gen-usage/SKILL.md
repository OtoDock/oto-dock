---
name: video-gen-usage
description: Generate AI videos from words, pictures, reference clips and voices, transitions between clips, and AI edits of a clip. Use when a task needs new video footage, a film made from references (a Blender layout, character sheets, voices), a bridge between two clips, or an edit of an existing clip.
---

## AI Video: Gemini Omni Flash and Seedance 2.5

- **`generate_video`**: a clip from words, from a picture to animate, or from references. Saves an MP4 and shows a player.
- **`generate_transition`**: a bridge between two clips. Returns the bridge only.
- **`edit_video`**: changes an existing clip with words (Seedance 2.5).
- **`finish_video`**: turns a Seedance 2.5 draft into 1080p.
- **`fetch_video`**: collects a Seedance 2.5 clip by the request id an earlier answer named, at no charge. With no id it lists the jobs whose clip was never saved.

### Which model

- **`omni-flash`** (default, Google's Gemini Omni Flash, the Google key): a simple clip, a first look at an idea, a seamless transition. 3 to 15 seconds, 720p (1080p and 4k upscaled), 16:9 or 9:16, about $0.07 a second. Up to 6 reference pictures, 3 per person for 2 people. It cannot follow a camera path or keep a voice.
- **`seedance-2.5`** (ByteDance's Seedance 2.5 through fal.ai, the fal.ai key): professional work with references, and every edit. 4 to 30 seconds, 480p to 4k. Up to 30 pictures, 10 clips it follows for the camera path and timing (30 seconds in all), and 10 sounds (a voice to keep).

### Prices (fal.ai and Google bill the install's own keys)

| Call | A second |
|---|---|
| Omni | $0.07 at 720p, $0.104 at 1080p, $0.209 at 4k |
| Seedance, no reference clip | $0.22 at 480p, $0.47 at 720p, $1.16 at 1080p, $1.84 at 4k |
| Seedance with reference clips | $0.13, $0.28, $0.70 or $1.14, counted on the clip's seconds and the reference clips' seconds |
| Seedance transition | the rate with no reference clip |
| Seedance edit (`edit_video`) | $0.26 at 480p, $0.57 at 720p, $1.39 at 1080p: the clip in and the clip out |
| A draft | the 480p rate: $0.22, or $0.13 counted on both clips' seconds with reference clips |
| A finish (`finish_video`, 1080p, on top of the draft) | $1.16, or $0.70 counted on the draft's seconds and its reference clips' seconds |

A 25 second 1080p shot with its 25 second camera reference costs about $35. Its 480p draft costs about $7. Draft first, look, then finish.

**Before you spend.** Make the shortest clip that shows the idea, and use 1080p only when the person needs it. In a chat, one draft needs no yes (it costs about $8 at most). Before several drafts in a row, say their total and wait for the person's yes. Before any other call over about $5, and before every finish, say the price and wait for the yes. In a task with nobody to ask, make only what the task's own instructions name.

### A film from references

1. **Layout.** Build the scene in Blender with plain shapes and the camera move. Render it to MP4 at 24 to 60 fps, as long as the shot. Detail comes later from the pictures.
2. **Look pictures.** Screenshot the Blender scene and turn each into a realistic still with `edit_image_ai` ("make this a realistic, cinematic live-action still").
3. **Characters.** One sheet per person: full body front, side, closer, close-up, in one picture. Use the same sheet in every shot.
4. **Voices.** Make each character's voice with the voice tool (a wav or mp3 of 2 to 30 seconds).
5. **Measure.** Read the camera clip's length with video-tools' `probe_media`. `reference_seconds` is the clips' whole seconds together, rounded up.
6. **Draft.** `generate_video` with `model: "seedance-2.5"`, `draft: true`, `duration_seconds` the clip's length, and the references.
7. **Finish.** When the person likes the draft, `finish_video` with the draft's path, the seconds it was made with and its `reference_seconds`. With reference clips, finish within a day, while the uploads last.
8. **Cut.** Assemble shots, real footage and sound with video-tools.

### Prompting Seedance 2.5

- The references are named in the order given: `@Image1`, `@Image2`, then `@Video1`, then `@Audio1`.
- Give each reference one job, and say what it must not do: "@Video1 gives the camera path and timing only, do not copy its look or its shapes." "@Image1 is Anna's face and clothes." "@Image3 is the hallway's look." "@Audio1 is Anna's voice."
- Write the shot in this order: scene, the action beat by beat, the camera, timing, sound and dialogue, style.
- One main action and one camera move per shot. Several shots are several calls, cut together later.
- Match `duration_seconds` to the camera reference.

### Prompting Omni

Shorter and less rigid. Describe the scene, subject, action, light and camera in film words ("slow push-in", "tracking shot").

### Transitions

- `omni-flash` (default): from the first clip's last frame to the second clip's first frame, 3 to 10 seconds, 720p. Seamless by construction.
- `seedance-2.5`: the same two frames, 4 to 30 seconds, up to 1080p.
- A creative bridge that watches both clips: `generate_video` with `seedance-2.5` and both clips as `reference_videos`.
- Assemble clip, bridge and clip with video-tools. Check the joins with video-tools' `render_frames` and grade the bridge to match. If a bridge reads as a plain dissolve, use video-tools' free `dissolve` instead.

### Rules

- A refusal costs nothing at the vendor, but measure first so you are not refused.
- Use only faces and voices the person may use. A face or a voice the person gives you for the work, or that a task's instructions name, is theirs to use: do not ask again. Never look for one yourself.
- A Seedance call can take up to half an hour. In a chat, a call still running after two and a half minutes goes on as a job. The tool answers that it is still running, and the clip comes to the chat as a new message when it is ready. Do not ask for it again. In a phone call, a meeting or an app's tool button there is no job. The clip must be ready within the caller's wait, ten minutes at most. After that fal is asked to cancel it.
- A call that left a clip the vendor bills, or may bill, answers "Not saved, and counted". When it names a request id, fetch the clip with `fetch_video` before you make it again: fal keeps it a day, and a fetch costs nothing.
- A call that was stopped or cancelled answers who stopped it. When the provider had already started the clip, it is counted, and a clip it still makes within a minute is saved and comes to the chat. When none was saved, the chat says so with the clip's id: fetch it later with `fetch_video` and that id, and never make it again. A call whose session ended answers nothing. Call `fetch_video` with no id to see what is waiting.
- A clip of Omni's cannot be fetched later. Making it again is billed again.
- Pictures, clips and sounds sent to Seedance, faces and voices among them, go to fal.ai, where anyone with a link can open them for a day. fal is asked to keep no copy of the request.
- Pictures sent to Omni go to Google, which stores them with the request.
- Google does not edit an uploaded video in the EEA, Switzerland or the UK. Every edit runs on Seedance 2.5.
- Saved MP4s land under `generated-assets/` unless `save_path` names another place.
