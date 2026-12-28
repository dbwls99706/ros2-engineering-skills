<!-- Excerpt of references/communication.md at 94ff52c: counterexample input for tests/test_zenoh_reference.py. -->

**Router modes:**

- **Standalone router:** Required for multi-machine setups. Start before launching nodes:

  ```bash
  ros2 run rmw_zenoh_cpp rmw_zenohd
  ```

- **Peer-to-peer:** For small deployments (e.g., single robot), nodes can discover
  each other directly without a router using multicast scouting.
- **Client mode:** For constrained devices (e.g., microcontrollers, edge devices),
  connect to a router without participating in mesh routing:

  ```bash
  export ZENOH_SESSION_CONFIG_URI=file://$(pwd)/zenoh_client_config.json5
  ```

