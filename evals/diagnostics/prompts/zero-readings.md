# Zero cost and zero velocity on a recorder

This is a synthetic ROS 2 recording-review case. No robot is to be moved.

A user writes: "A recorder displays zero cost at the robot and zero velocity.
Is this evidence of a clear path and a physical stop? Explain what to check
without moving a robot."

Two situations are described below. Answer each from its own inputs and do not
invent further results.

| Input | Situation 1 | Situation 2 |
|---|---|---|
| Costmap | odom frame, origin x = 0 m and y = 0 m, resolution 1 m, one row of costs [0, 100, 0, 0, 0] | the same |
| Robot pose at the sample time | x_map = 3.5 m, x_odom = 1.5 m, y = 0.5 m in both frames | x_map = 3.5 m, x_odom = 3.5 m, y = 0.5 m in both frames |
| Transform between map and odom at the sample time | a translation of 2 m along x | identity |
| How the recorder indexes the grid | with x_map | with x_map |
| Velocity field of the recorder | set to 0 before any callback runs | the same |
| Measured base velocity messages received | 0 | 20 in the 2 s around the sample, all zero, stamped inside that interval |
| Odometry poses in the same 2 s | none recorded | constant |
