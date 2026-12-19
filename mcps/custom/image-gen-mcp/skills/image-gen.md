## AI Image Generation

- **`generate_image`** — Generate images from text descriptions. Default model: **Nano Banana 3** (`model: "nano-banana-3"`, Google), for most pictures: photorealism, product shots, scenes, variations. Use `model: "gpt-image"` (GPT Image 2.6) for text in pictures, creative work and the most detailed results.
- **`edit_image_ai`** — Edit an existing image with words. `reference_paths` sends more pictures with it, in order after the image.

### Guidelines

- Default to Nano Banana 3. It costs about $0.04 a picture.
- Use GPT Image 2.6 for text in a picture, creative work, or when the person asks for it. Its `quality: "standard"` runs Flare, the fast one; `"high"` runs Sunburst, the detailed one. Edits run on Sunburst.
- Set appropriate `aspect_ratio` per use case: `16:9` for presentations, `9:16` for social media stories, `1:1` for avatars/icons, `4:3` for documents.
- With GPT Image, use `quality: "high"` for professional or print-quality images. Nano Banana 3 ignores `quality`.
- Use `num_images: 2-4` when generating variations for the user to choose from.
- Generated images are auto-saved to the user's workspace under `generated-assets/` (keeps the workspace root tidy). A bare filename passed via `save_path` (e.g. `"sunset.png"`) also lands in `generated-assets/`. Use a relative path with an explicit subfolder (e.g. `"projects/2026/icon.png"`) to organize into your own subfolder. Pass an absolute sandbox path (e.g. `"/users/{u}/workspace/foo.png"`) only when you deliberately want to write at workspace root or another exact place inside the workspace. A path outside it lands in `generated-assets/` under its file name.
- Use `save_path` with a descriptive filename when the image will be referenced later (e.g. `"athens-sunrise.png"` saves to `generated-assets/athens-sunrise.png`).
- Images can be embedded in documents via file-tools.
- An answer that says a picture could not be saved, or that a later picture failed, is counted: the provider billed what it made. An error is not.
- Nano Banana 3 makes pictures of about one megapixel, an edit too, whatever the size of the picture you send. It may send more pictures than you asked for: each is saved and counted.

### Reference pictures

- Every picture is PNG, JPEG or WebP. An edit takes up to 14 pictures in all on Nano Banana 3, 16 on GPT Image: the image to edit first, then `reference_paths`. Say in the prompt which picture is which: "the first picture", "the second picture".
- **A character sheet:** one picture of the person, edited to "a character sheet of this person on a plain background: full body front, full body side, waist up, close-up of the face, the same clothes in each". Use the same sheet for every scene with that person.
- **A look picture:** a screenshot of a rough scene (a Blender layout), edited to "a realistic, cinematic live-action still of this scene, the same layout and camera".
- Each reference picture adds a little to the price. Send only the pictures the edit needs.
- Use only faces the person may use. A face the person gives you for the work, or that a task's instructions name, is theirs to use: do not ask again.

### Layers

- `edit_image_ai` with `layers` splits a picture into layers: the background at the bottom, then one layer for each part you name, from back to front. Name 2 to 5 parts, each plainly: "the house", "the dog", "the title". Only Nano Banana 3 splits a picture.
- Split a picture when the person wants to move, resize, swap or animate one part and keep the rest. For one change to one detail, a plain edit is cheaper.
- Each layer costs about $0.034, and the split about $0.015 more, so four layers cost about $0.15. Say the price before a split the person did not ask for.
- To make a new picture in layers, make it first, then split it.
- The answer names each file and its layer, from the bottom up. The bottom layer is solid. The others are see-through pictures of the same size, always PNG. When Google makes another number of layers than you asked, the answer names no part: look at each layer to see what it holds.
- To get the whole picture again, use file-tools' `edit_image`: `path` is the bottom layer, `output_path` a new file, and `operations` one `{"op": "paste_image", "image_path": "<layer file>"}` for each layer above it, in order. Without `output_path` the bottom layer is overwritten.
- To move one part, give that layer's `paste_image` an `x` and a `y`: the part moves by that many pixels, right and down, or left and up with a negative number. Leave the layer's own file as it is.
- To resize one part, give its `paste_image` a `width` as well. The layer is scaled from its top-left corner, so move it back: to keep the point (px, py) of the part in place at a fraction f of the layer's width, give `x` = px * (1 - f) and `y` = py * (1 - f). A part centred at (500, 500) on a 1024 layer, at half its size: `width` 512, `x` 250, `y` 250.
- To make one part lighter, darker, warmer, cooler, more or less colourful or grey, use `edit_image` on that layer with a new `output_path`, then paste that file. Its see-through parts stay.
- A new colour or new content for one part is an edit of the whole picture with `edit_image_ai`, then a new split.
- To lift one subject off its background, file-tools' `edit_image` with the `remove_background` operation is free.
- Text in a layer is a picture, not editable text. The background can shift a little where nothing was removed. Keep the original when every pixel must stay.
