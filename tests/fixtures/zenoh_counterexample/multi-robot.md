<!-- Excerpt of references/multi-robot.md at 94ff52c: counterexample input for tests/test_zenoh_reference.py. -->


### Zenoh (best for scale)

Router-based discovery that scales linearly. For WAN, chain routers across sites.

```bash
ros2 run rmw_zenoh_cpp rmw_zenohd          # central router
export RMW_IMPLEMENTATION=rmw_zenoh_cpp     # on each robot
```
