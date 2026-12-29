# XR_System_rig — Rig Software

This repository holds the software that runs **on the camera rig** of a base-free virtual production and augmented reality (VP/AR) system. A **ZED 2i** stereo camera is mounted next to a production camera (the _plate camera_, whose image is the plate the CG is composited into). A **Jetson AGX Orin** on the rig reads the ZED and sends the camera movement, the depth of the scene and the performer's skeleton over Wi-Fi to a workstation, where **Unreal Engine 5** renders and composites the CG in real time.

"Base-free" means that the tracking needs no external base stations or markers: the ZED on the rig measures its own movement.

| Folder                        | Purpose                                                                                       | When it is used                                        |
| ----------------------------- | --------------------------------------------------------------------------------------------- | ------------------------------------------------------ |
| [`multi_arch/`](multi_arch)   | Live system: tracking, depth and body data, clock alignment, scene scan for the lighting node | While shooting                                         |
| [`recording/`](recording)     | Records calibration datasets from the ZED                                                     | Before a shoot, when the cameras or lens have changed  |
| [`diagnostics/`](diagnostics) | Measures how reliably the ZED delivers frames                                                 | After hardware or SDK changes, or when tracking stalls |
| [`mono_arch/`](mono_arch)     | Earlier version for a single Windows PC                                                       | Kept for reference, not maintained                     |

---

## Contents

- [How the live system works](#how-the-live-system-works)
- [Design decisions](#design-decisions)
- [Interfaces](#interfaces)
- [Setup](#setup)
- [Running the rig](#running-the-rig)
- [Scene scan for the lighting node](#scene-scan-for-the-lighting-node)
- [Configuration](#configuration)
- [Reading the status line](#reading-the-status-line)
- [Log files](#log-files)
- [Measured performance](#measured-performance)
- [Recording a calibration dataset](#recording-a-calibration-dataset)
- [Frame gap test](#frame-gap-test)
- [Known limits](#known-limits)
- [Troubleshooting](#troubleshooting)
- [Related repositories](#related-repositories)

---

## How the live system works

Two programs run on the Jetson. `zed_ndi_streamer.py` owns the camera and produces all data. `zed_clock_responder.py` lets the workstation work out how far apart the two computers' clocks are.

```mermaid
flowchart LR
    ZED["ZED 2i"] -->|USB| GRAB

    subgraph Jetson["Jetson AGX Orin (rig)"]
        subgraph Streamer["zed_ndi_streamer.py"]
            GRAB["grab: depth, tracking, body model"] --> POSE["1. camera pose"]
            GRAB --> DEPTH["2. depth map"]
            GRAB --> BODY["3. skeletons"]
            DEPTH --> ENC["encode to 8-bit codes"] --> SEND["NDI send"]
            DEPTH -.->|"on request"| SNAP["scene_snapshot.py"]
        end
        CLOCK["zed_clock_responder.py"]
    end

    subgraph PC["Workstation (Unreal Engine 5)"]
        LL["ZED LiveLink plugin"]
        NDI["NDI receiver, occlusion materials"]
    end

    LIGHT["Lighting node<br/>(XR_System_Lighting)"]
    SNAP -.->|"TCP 2002, depth + pose"| LIGHT
    POSE -->|"UDP 2000"| LL
    BODY -->|"UDP 2000"| LL
    SEND -->|"NDI"| NDI
    LL <-->|"UDP 2001, clock exchange"| CLOCK
```

For every camera frame, the streamer:

1. **Grabs the frame.** One ZED SDK instance computes depth (NEURAL mode), the camera position and the body model.
2. **Sends the camera pose** at once, as a UDP packet.
3. **Copies the depth map** into a queue. Two background threads encode it and send it over NDI, a protocol for sending video over a network.
4. **Sends the skeletons**, one packet per tracked person.

Everything produced from one frame carries the same capture time, so the workstation can tell which pose, depth map and skeleton belong together.

---

## Design decisions

### One process owns the camera

An earlier version used two programs: one for depth, and the Stereolabs sender `ZED_livelink_mono` for tracking, fed by a local video stream of the first. Depth was therefore computed twice, and the tracking data took a detour through a video encoder and decoder. Merging both into one process removed that detour (see [Measured performance](#measured-performance)). The packets keep the format of the Stereolabs sender, so the Unreal Engine plugin needs no separate mode for them.

### The camera pose is sent first

A late camera pose makes the whole virtual scene slide against the real one, so it is the most time-critical output. The body model is the slowest step. Sending the pose before the depth map, and the skeletons last, means that a slow body model can lower the frame rate, but it no longer delays the pose of the current frame.

### Old frames are dropped, not queued

If encoding or sending falls behind, the oldest waiting depth frame is discarded. The queues hold two frames at most. For live compositing, a missing depth frame is less harmful than a delay that keeps growing.

### Unreliable depth is marked, not guessed

The ZED SDK gives each depth pixel a confidence value from 1 (reliable) to 100 (unreliable). Pixels above the threshold (default 50) are removed on the Jetson and sent as an explicit "invalid" code. "Far away" and "unknown" are therefore different values, and the renderer decides how to treat unknown pixels. How many pixels this removes, and where, is analysed in [`XR_System_Occlusion`](https://github.com/Muhannad7794/XR_System_Occlusion).

### The rig also scans the scene for the lighting node

The lighting node knows the direction of every lamp, but not its distance. The ZED can measure that distance, but only one program can use the camera. The streamer therefore answers scan requests itself. Without a request, this costs one comparison per frame. During a request, a reduced depth map is copied for a few frames, after the camera pose has been sent. Only frames with a valid camera position are used. If the scan service cannot start, the rig runs without it.

### The person mask is optional

The body model can also return the outline of each person. With `enable_segmentation`, this mask travels in the alpha channel of the depth video, so that it always belongs to the same image as the depth. The depth frame then waits for the body model, which makes it a few milliseconds later. The setting is off until the Unreal Engine materials use the mask.

### The clocks are compared, not synchronised

The ZED stamps each frame with the Jetson's clock, while Unreal Engine uses the workstation's clock. Instead of changing either clock, the workstation measures the difference between them. It sends a small packet with its own time, and the Jetson adds its receive and reply times:

```
offset     = ((t1 - t0) + (t2 - t3)) / 2      Jetson clock minus workstation clock
round trip = (t3 - t0) - (t2 - t1)

t0  request sent (workstation)      t1  request received (Jetson)
t3  reply received (workstation)    t2  reply sent (Jetson)
```

The formula assumes that both directions take equally long. When they do not, the error of one exchange is at most half its round trip, so the plugin prefers the exchanges with the shortest round trip. This needs no administrator rights or system service on the workstation.

---

## Interfaces

| Data           | Transport   | Port or name       | Content                                                                                                     |
| -------------- | ----------- | ------------------ | ----------------------------------------------------------------------------------------------------------- |
| Camera pose    | UDP, JSON   | 2000               | Position, orientation, capture time                                                                         |
| Skeletons      | UDP, JSON   | 2000               | 38 joints per person (BODY_38), capture time                                                                |
| Depth map      | NDI video   | `ZED_Depth_Stream` | 8-bit depth codes; NDI timecode = capture time                                                              |
| Clock exchange | UDP, binary | 2001               | See the header of [`zed_clock_responder.py`](multi_arch/zed_clock_responder.py)                             |
| Scene scan     | TCP, HTTP   | 2002               | Depth maps, lens values and camera pose on request, see [`scene_snapshot.py`](multi_arch/scene_snapshot.py) |

Positions are in millimetres, in a right-handed coordinate system with Y up. Capture times are nanoseconds since 1 January 1970 (Jetson clock).

### Depth codes

| Code       | Meaning                                                                                                        |
| ---------- | -------------------------------------------------------------------------------------------------------------- |
| 0 to 235   | Valid depth, linear from `--depth-min` (0.5 m) to `--depth-max` (6.0 m)                                        |
| 236 to 254 | Never sent. This gap keeps small changes from video compression from turning a valid code into the invalid one |
| 255        | No reliable depth                                                                                              |

```
code = round(235 * (depth - depth_min) / (depth_max - depth_min))
```

**Alpha channel (person mask).** With `enable_segmentation`, 255 marks a pixel of a tracked person and 0 any other pixel. A frame without a mask has 255 everywhere, which means "no information": the receiver should then use the depth codes alone. The depth codes never depend on the mask.

With the default range, one code step is 5.5 m / 235 = **23 mm**. This is the finest depth difference the renderer can receive. A shorter range gives finer steps: 1 m to 4 m gives 13 mm.

> **The depth range must be the same on both sides.** The streamer prints the values to enter in Unreal Engine (`DepthMin`, `DepthMax`) when it starts. If they differ, every distance is scaled wrongly and occlusion fails.

---

## Setup

### Hardware and system

| Component    | Used here                                                                                                      |
| ------------ | -------------------------------------------------------------------------------------------------------------- |
| Rig computer | Jetson AGX Orin, L4T R36.4.3 (JetPack 6.2), CUDA 12.6                                                          |
| Camera       | ZED 2i, connected directly by USB                                                                              |
| ZED SDK      | 5.2, with its Python API (`pyzed`)                                                                             |
| Workstation  | Windows PC with Unreal Engine 5.4 and [`XR_System_runtime`](https://github.com/Muhannad7794/XR_System_runtime) |
| Network      | Both computers on the same local network, 5 GHz Wi-Fi recommended                                              |

### Python packages on the Jetson

| Package                                                | Needed by                                        |
| ------------------------------------------------------ | ------------------------------------------------ |
| `pyzed` (installed with the ZED SDK)                   | Streamer, recorder, frame gap test               |
| `numpy`                                                | Streamer, recorder                               |
| `ndi-python` (`pip3 install ndi-python`)               | Streamer                                         |
| OpenCV with the ArUco module (`opencv-contrib-python`) | Recorder: preview, snapshots and board detection |

`tmux` must be installed for `start_rig.sh`. It keeps the programs running when the SSH connection drops.

### Install the rig software

The rig runs directly from the clone:

```bash
git clone https://github.com/Muhannad7794/XR_System_rig.git
cd XR_System_rig
```

Then set `ip` in `multi_arch/ZEDLiveLinkConfig.json` to the address of the workstation.

> `start_rig.sh` finds the files relative to its own location, so the clone can be placed in any folder. Changes take effect at the next start.

---

## Running the rig

Connect to the Jetson and start both programs:

```bash
ssh <user>@<jetson-ip>
~/XR_System_rig/start_rig.sh
```

The script sets the Jetson to its highest performance mode, stops earlier rig processes and opens a `tmux` window: streamer above, clock responder below.

Every run writes its own [log files](#log-files). A label makes a run easy to find again:

```bash
~/XR_System_rig/start_rig.sh wall_power
```

> `start_rig.sh` stops only an earlier streamer and clock responder. End recordings and frame gap tests first, because only one program can use the camera.

The first start with a new ZED SDK version or body model can take several minutes, because the SDK downloads and optimises its AI models.

| Action                               | How                                                        |
| ------------------------------------ | ---------------------------------------------------------- |
| Leave the rig running and disconnect | `Ctrl+B`, then `D`                                         |
| Return to the window                 | `tmux attach -t zed_rig`                                   |
| Move between the two panes           | `Ctrl+B`, then an arrow key                                |
| Stop                                 | `Ctrl+C` in each pane, then `tmux kill-session -t zed_rig` |

**Commands while the streamer runs** (type in the upper pane, then Enter):

| Command | Effect                                                                     |
| ------- | -------------------------------------------------------------------------- |
| `c 50`  | Sets the confidence threshold (0 to 100). Lower removes more pixels        |
| `b`     | Switches the refinement off and on, for comparison (off = SDK default, 95) |
| `h`     | Lists the commands                                                         |

---

## Scene scan for the lighting node

While the rig is running, [`XR_System_Lighting`](https://github.com/Muhannad7794/XR_System_Lighting) can request a depth scan to find the positions of the lamps. Nothing has to be started on the rig for this. On the lighting computer:

```bash
./setup_scan.sh
```

- **Scan after every start of the rig software.** Each start sets a new origin for all positions, so lamp positions from an earlier run no longer fit.
- **Keep the rig still** during the scan, and make sure the backs of the lamps are visible and lit.
- **Do not scan during a take.** The default scan of 10 frames sends about 10 MB over the same Wi-Fi as tracking and depth.

The upper pane reports each scan with a `[SNAPSHOT]` line.

> The scan service has no password. Use it on a trusted network only.

To test it without the lighting node, from any computer on the network:

```bash
curl -o scan.npz "http://<jetson-ip>:2002/snapshot?frames=10"
```

---

## Configuration

**[`ZEDLiveLinkConfig.json`](multi_arch/ZEDLiveLinkConfig.json)** holds the camera, tracking and network settings. Changes take effect at the next start.

| Setting                           | Value             | Meaning                                                                                                                       |
| --------------------------------- | ----------------- | ----------------------------------------------------------------------------------------------------------------------------- |
| `ip`, `port`                      | workstation, 2000 | Destination of the pose and skeleton packets                                                                                  |
| `connection_type`                 | `MULTICAST`       | Only sets the reach of multicast packets. With the address of a single computer in `ip`, the packets go to that computer only |
| `send_camera_pose`, `send_bodies` | `true`            | Switches each output. `send_bodies: false` also switches the body model off                                                   |
| `input`, `input_path`             | `USB_ID`, 0       | Camera source. `USB_SERIAL` selects a camera by serial number, `SVO` plays a recording for tests without a camera             |
| `resolution`, `fps`               | `HD1080`, 30      | Camera mode                                                                                                                   |
| `depth_mode`                      | `NEURAL`          | Depth method. The occlusion filters are tuned for this mode                                                                   |
| `mode`                            | `GEN_1`           | Positional tracking method: `GEN_1`, `GEN_2` or `GEN_3`. `GEN_1` is the default of ZED SDK 5.2                                |
| `set_floor_as_origin`             | `true`            | Height is measured from the detected floor                                                                                    |
| `enable_area_memory`              | `true`            | Recognises known places again and corrects accumulated drift                                                                  |
| `enable_imu_fusion`               | `true`            | Combines the images with the ZED's motion sensor                                                                              |
| `detection_model`                 | `HUMAN_BODY_FAST` | Body model. `MEDIUM` and `ACCURATE` lower the frame rate (see below)                                                          |
| `body_format`                     | `BODY_38`         | 38-joint skeleton expected by the Unreal Engine project                                                                       |
| `enable_segmentation`             | `false`           | Sends the person mask in the alpha channel of the depth video. Needs `send_bodies`                                            |
| `SceneSnapshotParameters`         | `true`, 2002      | `enabled` and `port` of the scene scan                                                                                        |

**Streamer options** (`python3 zed_ndi_streamer.py --help`):

| Option                       | Default                 | Meaning                            |
| ---------------------------- | ----------------------- | ---------------------------------- |
| `--confidence`               | 50                      | Confidence threshold at start      |
| `--depth-min`, `--depth-max` | 0.5, 6.0                | Depth range in metres              |
| `--bypass`                   | off                     | Starts without refinement          |
| `--config`                   | file next to the script | Other configuration file           |
| `--async-send`               | off                     | Sends NDI frames in the background |

---

## Reading the status line

Every five seconds the streamer prints one line, for example:

```
15:42:10 | camera 29.9 fps, 0 frames lost, longest gap 36 ms | depth sent 29.9 fps, 71 ms after capture | camera poses 29.9/s | people 1 | no depth 12.8%
```

| Field | Meaning | Healthy at 30 fps |
| --- | --- | --- |
| `camera` | Frames received from the camera, frames lost before they reached the software, and the longest time between two captures | Close to 30, 0 lost, gap near 33 ms |
| `depth sent` | Depth frames sent, and the mean age of the image at that moment | Same rate as the camera |
| `depth frames SKIPPED` | Depth frames given up because the software was too slow. Shown only when it happens | Not shown |
| `camera poses` | Tracking packets sent per second | Same rate as the camera |
| `TRACKING LOST` | Frames in which the camera did not know its position. Shown only when it happens | Not shown |
| `people` | Largest number of people tracked at the same time | Depends on the scene |
| `no depth` | Share of pixels without a usable depth value | Depends on the scene |
| `person mask` | Share of depth frames with a person mask. Shown only with `enable_segmentation` | Near 100% with a person in view |

---

## Log files

Every run creates the folder `logs/<date>_<time>[_<label>]/`. Git ignores it. The camera loop only places a row in memory; separate threads write to the disk. `--no-log` switches the logs off. Old runs are not deleted automatically. One hour needs about 20 MB.

**`frames.csv`: one row per camera frame**

| Column | Meaning |
| --- | --- |
| `capture_time` | Time at which the image was taken, clock of the Jetson |
| `seconds_since_start` | The same, counted from the first frame |
| `frame_number` | Counts the frames received by the software |
| `time_since_previous_capture_ms` | 33 is normal at 30 fps. 67 means one lost frame, 100 means two |
| `frames_lost_before_this_one` | Lost frames, calculated from that time |
| `frames_lost_total_counted_by_zed_sdk` | Lost frames since the start, as counted by the ZED SDK itself |
| `failed_camera_reads_before_this_one`, `last_camera_read_error` | Errors reported by the camera, normally 0 and empty |
| `wait_for_frame_and_depth_calculation_ms` | Duration of the camera call: waiting for the image and calculating its depth and position |
| `image_age_when_received_ms` | Time from the capture until the camera call was finished. Rises when the calculation is slow, not when frames are lost |
| `image_age_when_camera_pose_sent_ms`, `image_age_when_depth_sent_ms` | Time from the capture until the result was sent |
| `depth_encoding_duration_ms`, `depth_sending_duration_ms`, `body_tracking_duration_ms` | Duration of the single steps |
| `depth_frame_result` | `sent`, or the step before which the depth frame was skipped |
| `pixels_without_depth_percent` | Share of pixels without a usable depth value |
| `people_tracked` | Number of tracked people |
| `camera_tracking_state` | `OK`, or the reason why the camera does not know its position |
| `camera_position_x_mm`, `_y_mm`, `_z_mm` | Camera position (x right, y up, z backward) |
| `camera_movement_since_previous_frame_mm`, `camera_rotation_since_previous_frame_degrees` | Movement between two frames. With the camera at rest, this is the trembling of the tracking |

**`system.csv`: one row per second**

Temperatures, supply voltages and currents, processor and graphics clocks, and the counters of over-current events since boot. The sensor names come from the board. A clock that falls during a run, or a counter that rises, means that the Jetson limited itself.

**`clock_requests.csv`: one row per time request of the workstation**

| Column | Meaning |
| --- | --- |
| `request_received_time`, `workstation_address`, `request_number` | When, from whom, and the running number given by the workstation |
| `requests_missing_before_this_one` | Requests that never arrived. Shows losses in the network |
| `time_since_previous_request_ms` | Time between two requests |
| `reply_preparation_microseconds` | Time needed to answer |

**`settings.json`** holds the software version and all settings of the run. **`kernel_messages.txt`** holds the USB and power messages of the system. It is written only when the streamer is stopped with Ctrl+C.

---

## Measured performance

Measured in December 2026 on the hardware above with ZED SDK 5.2, HD1080 at 30 fps, NEURAL depth and one person in view. The ranges are read from logs of individual test runs, not from a controlled benchmark.

### Delay of the tracking data

Time from the capture of a ZED frame until its data arrives in Unreal Engine, for camera and skeleton packets together, with the `ACCURATE` body model:

| Version                                                           | Shortest     | Mean          |
| ----------------------------------------------------------------- | ------------ | ------------- |
| Two processes (`ZED_livelink_mono` and a separate depth streamer) | about 250 ms | 290 to 330 ms |
| One process                                                       | about 80 ms  | about 100 ms  |
| One process, camera pose sent first                               | 40 to 47 ms  | about 72 ms   |

The shortest value in the last row belongs to the camera pose. The mean also contains the slower skeleton packets and changes with the load on the Wi-Fi.

### Cost of the body model

| Body model            | Frame rate     |
| --------------------- | -------------- |
| Off                   | 29.9 fps       |
| `HUMAN_BODY_FAST`     | 29 to 30 fps   |
| `HUMAN_BODY_MEDIUM`   | about 24.6 fps |
| `HUMAN_BODY_ACCURATE` | about 21.5 fps |

Depth and body model share the same GPU. With the two larger models, one frame takes longer than the 33.3 ms available at 30 fps. `FAST` is therefore the current setting.

### Time per stage with `HUMAN_BODY_FAST`

| Stage                      | Mean        |
| -------------------------- | ----------- |
| Grab to camera pose sent   | 0.5 ms      |
| Depth encoding             | 12 ms       |
| NDI send call              | 7 ms        |
| Grab to depth sent         | 30 to 31 ms |
| Waiting for the body model | 7 to 9 ms   |

---

## Recording a calibration dataset

[`record_zed_svo.py`](recording/record_zed_svo.py) records the ZED in its own format (SVO2) with **manual** exposure, gain and white balance. A short exposure reduces motion blur, which matters because the calibration needs sharp board corners. The plate video is recorded at the same time on the workstation.

Stop the rig first, because only one program can use the camera. From the root of the clone:

```bash
python3 recording/record_zed_svo.py --exposure-ms 4 --gain 30 --wb 4500
```

Open `http://<jetson-ip>:8080` in a browser on the same network. The page shows the live image, the controls and the detected calibration board:

| Board colour | Meaning                                                  |
| ------------ | -------------------------------------------------------- |
| Green        | At least half of the corners detected                    |
| Orange       | Usable, but less than half detected                      |
| Red          | Too few corners (below `--min-corners`, 15), or no board |

> The page has no password. Use it on a trusted network only.

**Procedure**

1. Adjust exposure, gain and white balance until the image is bright enough without clipping.
2. Start the plate recording on the workstation, then type `rec dataset_07` in the command box, or press **REC** for an automatic name.
3. Cover both lenses with an opaque card for 1 to 2 seconds. The dark period is visible in both recordings and marks the usable start.
4. Hold the board still for 1 to 2 seconds in each pose. Cover the centre, edges and corners of the plate image, at different distances and tilts.
5. Cover both lenses again, press **STOP**, and stop the plate recording.
6. Copy the files and the plate video to `data/raw/<dataset name>/` in [`XR_System_Occlusion`](https://github.com/Muhannad7794/XR_System_Occlusion), which computes the calibration.

**Output** (default folder `~/zed_recordings`, changed with `--out-dir`):

| File                    | Content                                                                                       |
| ----------------------- | --------------------------------------------------------------------------------------------- |
| `<name>.svo2`           | The recording                                                                                 |
| `<name>_timestamps.csv` | One row per frame: capture time, exposure, gain. The pipeline checks the recording against it |
| `<name>_events.csv`     | Markers set with **MARK**                                                                     |
| `<name>_board.csv`      | Board detections: corners, distance, tilt                                                     |
| `<name>_settings.json`  | Camera, SDK version and settings at the start                                                 |

The folder lies outside the repository on purpose: recordings are too large for Git, and must survive when the repository is cleaned or cloned again.

---

## Frame gap test

[`grab_test.py`](diagnostics/grab_test.py) answers one question: **does the ZED deliver every frame, and if not, what causes the gaps?** It reads frames without the rest of the rig software and stores the capture time of each one. At 30 fps, frames are 33.3 ms apart. An interval above 1.5 times that means at least one frame is missing.

Stop the rig first, then run from the root of the clone:

```bash
python3 diagnostics/grab_test.py --label sdk52                    # camera only
python3 diagnostics/grab_test.py --label sdk52 --exposure 30      # fixed exposure
python3 diagnostics/grab_test.py --label sdk52 --load tracking    # with depth and tracking
```

Each run lasts 180 seconds (`--seconds`). Changing one condition at a time narrows down the cause:

| Gaps appear                                   | Points to                                    |
| --------------------------------------------- | -------------------------------------------- |
| Even with the camera alone                    | ZED SDK, USB connection, power or the camera |
| Only with automatic exposure                  | Exposure control                             |
| Only with `--load tracking`                   | Processing load                              |
| In none of these runs, but in the live system | The workload of the full streamer            |

Results are written to `diagnostics/grab_test_logs/`: a JSON summary and a CSV with every frame for each run, and `runs.csv` with one line per run for comparison. Git keeps the summaries and `runs.csv`; the large per-frame files stay on the Jetson.

---

## Known limits

- **Occasional stalls of about 100 ms.** In a measurement of 50 five-second windows, about 17 contained such a stall. They occur while reading the camera, before any network transfer. The cause is not known yet; the frame gap test was written to find it.
- **The person mask has not been measured yet.** Its effect on the frame rate and on the depth delay is unknown for this hardware.
- **Depth outside the chosen range is clamped.** Everything beyond `--depth-max` is sent as the farthest value, and everything closer than `--depth-min` as the nearest.
- **Recordings depend on the SDK version.** An SVO2 file written by a newer ZED SDK may not open with an older one. The Docker image in `XR_System_Occlusion` has to match.

---

## Troubleshooting

| Problem                                                   | Check                                                                                                                                      |
| --------------------------------------------------------- | ------------------------------------------------------------------------------------------------------------------------------------------ |
| Camera does not open                                      | Another program is using it: the rig streamer, the recorder or the frame gap test                                                          |
| No tracking in Unreal Engine                              | `ip` in the configuration file, UDP port 2000 in the workstation's firewall, both computers on the same network                            |
| Tracking arrives, but capture times are not used          | The clock responder is running, and UDP port 2001 on the Jetson is reachable. The lower pane should list the workstation under `clients`   |
| `ZED_Depth_Stream` is not found                           | NDI searches the local network only. If an NDI Discovery Server is used, `NDI_DISCOVERY_SERVER` must be set on the Jetson before the start |
| Occlusion at the wrong distance                           | `DepthMin` and `DepthMax` in Unreal Engine match the values the streamer prints                                                            |
| The lighting node gets no scan                            | The upper pane shows `[SNAPSHOT] Depth snapshots available` at the start, and TCP port 2002 is reachable                                   |
| Scan refused: too few frames with a valid camera position | Tracking is lost. Point the rig at a part of the room with visible detail and repeat                                                       |
| Tracking delay varies strongly                            | Wi-Fi. On a busy 2.4 GHz band the clock exchange averaged 12 to 50 ms per round trip with time-outs; use 5 GHz                             |
| Frame rate below 30 fps with a person in view             | `detection_model` is not set to `HUMAN_BODY_FAST`                                                                                          |
| Code changes have no effect                               | The rig was not restarted: run `start_rig.sh` again                                                                                        |

---

## Related repositories

| Repository                                                                   | Role                                                                   |
| ---------------------------------------------------------------------------- | ---------------------------------------------------------------------- |
| [`XR_System_runtime`](https://github.com/Muhannad7794/XR_System_runtime)     | Unreal Engine project: receives this data, renders and composites      |
| [`XR_System_Occlusion`](https://github.com/Muhannad7794/XR_System_Occlusion) | Offline pipeline: temporal and spatial calibration, occlusion analysis |
| [`XR_System_Tracking`](https://github.com/Muhannad7794/XR_System_Tracking)   | Analysis and modelling of the camera smoothing                         |
| [`XR_System_Lighting`](https://github.com/Muhannad7794/XR_System_Lighting)   | Measures the lights of the set, using the scene scan of this rig       |