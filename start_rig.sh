#!/bin/bash
# Starts the rig software from this repository: the depth and tracking
# streamer and the clock responder, side by side in one tmux session.
#
# Usage: start_rig.sh [label]
# Every run writes its log files to logs/<date>_<time>[_<label>]. The label is
# optional and names the run, for example: start_rig.sh wall_power

SESSION="zed_rig"
REPO_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
RIG_DIR="$REPO_DIR/multi_arch"

# Letters, digits, - and _ only, so the label is safe in a folder name.
LABEL="$(printf '%s' "${1:-}" | tr -c 'A-Za-z0-9_-' '_')"
LOG_DIR="$REPO_DIR/logs/$(date +%Y-%m-%d_%H-%M-%S)${LABEL:+_$LABEL}"

for f in zed_ndi_streamer.py run_log.py scene_snapshot.py zed_clock_responder.py ZEDLiveLinkConfig.json; do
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
echo "Log files: $LOG_DIR"
# Top pane: streamer. Owns the camera, sends tracking (UDP) and depth (NDI).
tmux new-session -d -s "$SESSION" -c "$RIG_DIR"
tmux send-keys -t "$SESSION:0.0" "python3 zed_ndi_streamer.py --log-dir '$LOG_DIR'" C-m

# Bottom pane: clock responder. Answers time requests from the workstation.
tmux split-window -v -t "$SESSION:0" -c "$RIG_DIR"
tmux send-keys -t "$SESSION:0.1" "python3 zed_clock_responder.py --log-dir '$LOG_DIR'" C-m

tmux attach-session -t "$SESSION"
