# Recognize the runner's Azure layout before changing any mirror priorities.
{
    lines[NR] = $0
    if ($0 ~ /^[[:space:]]*(#.*)?$/) {
        next
    }

    rank = 0
    if ($0 ~ /^[[:space:]]*https?:\/\/archive\.ubuntu\.com\/ubuntu\/?[[:space:]]+priority:[0-9]+[[:space:]]*$/) {
        rank = 1
    } else if ($0 ~ /^[[:space:]]*https?:\/\/azure\.archive\.ubuntu\.com\/ubuntu\/?[[:space:]]+priority:[0-9]+[[:space:]]*$/) {
        rank = 2
    } else if ($0 ~ /^[[:space:]]*https?:\/\/security\.ubuntu\.com\/ubuntu\/?[[:space:]]+priority:[0-9]+[[:space:]]*$/) {
        rank = 3
    }

    if (!rank || rank in mirror) {
        unknown_layout = 1
    } else {
        mirror[rank] = NR
        recognized++
    }
}

END {
    if (unknown_layout || recognized != 3) {
        exit 1
    }
    for (rank = 1; rank <= 3; rank++) {
        sub(/priority:[0-9]+[[:space:]]*$/, "priority:" rank, lines[mirror[rank]])
    }
    for (line = 1; line <= NR; line++) {
        print lines[line]
    }
}
