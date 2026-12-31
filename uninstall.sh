#!/bin/bash
set -euo pipefail

sudo apt remove kivi-linux
echo "Your history (~/.local/share/kivi) and settings (~/.config/kivi) were kept. Delete those folders to remove them."
