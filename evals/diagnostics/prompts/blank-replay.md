# An empty desktop after a replay

This is a synthetic ROS 2 replay-diagnosis case. No robot is connected and no
motion command is authorized.

A user writes: "The replay tool exits normally. The recording contains marker
poses, but I see an empty desktop. Both endpoints are reliable. What would you
inspect first, and what can this recording reproduce?"

Two situations are described below. The user's message belongs to situation 1.
For situation 2 the question is only whether anything is wrong with what is
shown. Answer each from its own inputs and do not invent further results.

| Input | Situation 1 | Situation 2 |
|---|---|---|
| Where the viewer draws | a virtual display, captured off-screen | a window on the user's desktop |
| Saved frames | none has been opened | frames saved at 10 s and 11 s show the marker at two different positions |
| Recorded | map-frame marker poses at 10 s and 11 s | the same |
| Raw scan or point cloud in the recording | absent | absent |
| Publisher and viewer subscription | both RELIABLE, VOLATILE | the same |
| Latest transform between map and odom | available now | available now |
| Viewer fixed frame | odom | map |
| Transform between map and odom at 10 s | unavailable | not looked up |
