## What's new in v1.22

**Library data: take your work with you** (new Library data… button in the side panel)
- Export library data saves your tags, ratings, favourites, albums (with their order), smart albums and, if you tick it, your settings to one file. It can cover the whole library, what is showing, or just the selected images. The images themselves are not included
- Import library data loads such a file onto the images in this library. Images are matched by their content, not by where the files are, so it works across Windows, Mac and Linux and survives renamed or moved folders. Exact copies of the same image all receive the data
- Choose Merge (tags combined, the higher rating wins, any favourite stays) or Replace (matched images become exactly as in the file). Nothing changes for images that are not in the file
- A preview shows what would happen before anything does. Images in the file that are not in this library are listed, and Save report… writes the full list. A restore point is made first, and a failed import leaves nothing half-done
- Smart albums that point at an album or tag are carried by name, so they work on the other computer

**Relocate folders**
- Moved your pictures to another drive or computer? Enter the old folder and the new one and every image under it is pointed at the new place, with a preview that checks the files really exist there. Detect finds the common folder for you. It converts between Windows and Mac/Linux paths, updates watched folders, leaves alone anything that would clash with an image already at the new place, and makes a restore point

**Builds**
- The automatic builds now act as a gate: if the self-test fails on a system, nothing for that system is attached to the release. The self-test also opens the three new windows

Existing libraries work as they are. macOS and Linux downloads are attached automatically a few minutes after this release is published.
