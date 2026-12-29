# Dog Walk for Apple Watch

Records dog walks without pulling down cardio fitness or walking pace. It runs on the watch alone and is separate from
the hub.

- Each walk is saved to Health as an **Other** workout with the brand name "Dog Walk". Apple has no dog walking type and
  no "leave this out of my metrics" flag, and its cardio fitness estimates come from walking, running and hiking workouts.
- Calories, heart rate, distance and the GPS route are still recorded, and the walk counts toward the Activity rings.
- **Sniff stops** are counted when you stand still for 10 seconds or more. **Moving pace** leaves those stops out.
- Stop counts and moving time are saved in the workout's metadata.

Not affected: *Walking Speed* and *Walking Heart Rate Average* in Health. Apple works those out in the background, not
from the workout's type.

## Install

Needs a Mac with Xcode 16 or later, an iPhone, and a watch on watchOS 10 or later.

1. Install Xcode from the Mac App Store, open it once, and add the **watchOS** platform when asked.
2. Open `DogWalk.xcodeproj`. In Xcode → Settings → Accounts, add your Apple Account.
3. For both targets (**DogWalk** and **DogWalk Watch App**): Signing & Capabilities → choose your Team. If the bundle
   identifier is taken, change it in both; the watch app's must stay the other one plus `.watchkitapp`.
4. Connect the iPhone by cable. On the iPhone and the watch, turn on Settings → Privacy & Security → Developer Mode.
5. Choose the **DogWalk Watch App** scheme and your watch, then press Run.
6. On the first walk, allow Health (everything listed) and Location (While Using).

With a free Apple Account the app stops opening after 7 days until you press Run again. The paid Apple Developer Program
extends that to a year.

## Tests

`swift test` in this folder checks stop detection, pace and formatting; it doesn't need Xcode. Health and GPS recording
can only be checked on a watch.
