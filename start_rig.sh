#!/bin/bash
# Starts the rig software from this repository: the depth and tracking
# streamer and the clock responder, side by side in one tmux session.

SESSION="zed_rig"
RIG_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)/multi_arch"

for f in zed_ndi_streamer.py scene_snapshot.py zed_clock_responder.py ZEDLiveLinkConfig.json; do
  if [ ! -f "$RIG_DIR/$f" ]; then
    echo "[ERROR] Missing file: $RIG_DIR/$f"
    exit 1
  fi
done

echo "Setting maximum performance..."
sudo nvpmodel -m 0
sudo jetson_clocks

echo "Stopping earlier rig processes..."
tmux kill-session -t "$SESSION" 2>/dev/null
pkill -f "python3 zed_ndi_streamer.py"
pkill -f "python3 zed_clock_responder.py"
sleep 2

echo "Starting the rig from $RIG_DIR"
# Top pane: streamer. Owns the camera, sends tracking (UDP) and depth (NDI).
tmux new-session -d -s "$SESSION" -c "$RIG_DIR"
tmux send-keys -t "$SESSION:0.0" 'python3 zed_ndi_streamer.py' C-m

# Bottom pane: clock responder. Answers time requests from the workstation.
tmux split-window -v -t "$SESSION:0" -c "$RIG_DIR"
tmux send-keys -t "$SESSION:0.1" 'python3 zed_clock_responder.py' C-m

tmux attach-session -t "$SESSION"
