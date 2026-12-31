# ROS CI execution and diagnosis

## Build is not execution

`tests/Dockerfile.ros2-test` builds the dependency environment and copies the
repository. It does not run tests in cached image layers. Its default command is
`tests/run_ros2_container_tests.sh`, not an unconditional success message.

Both CI and local Linux development use:

```bash
bash tests/run_ros2_tests.sh humble
bash tests/run_ros2_tests.sh humble jazzy kilted lyrical rolling
```

The host needs Docker with Buildx and GNU `timeout`. Each distribution uses a
uniquely named `docker-container` builder, loads the completed image, inspects it,
and executes the suite in a fresh `--init --network none` container. All names are
owned by that invocation; cleanup does not prune unrelated Docker resources.

The core suite and the gates of the reference suite that create nodes use ordinary topic and
node names, so they refuse to start outside such a container (`tests/gate_isolation.py`): an interface other than
loopback is up, no container mark is present, or one of the serial, I2C, SPI, GPIO, and USB
device files that it looks for is. The limiter gate also refuses when something already uses
its ROS domain. This is no proof of isolation. A robot process in the same network namespace
would still be reachable, and neither `ROS_DOMAIN_ID` nor `ROS_LOCALHOST_ONLY` separates it.

Image build, container execution, and cleanup have bounded deadlines. A build
failure, runtime failure, or timeout returns nonzero. An exporter printing `DONE`
is not sufficient: the build command must return zero, the image must be present,
and the runtime suite must finish. Logs are piped with `pipefail`, so `tee` cannot
turn a failed Docker command into success. Cleanup preserves the original result.

## Supported and legacy distributions

The matrix names five distributions, but they do not carry the same claim. A
distribution inside its upstream support window is a supported target. One past
its end of life stays in the matrix as a legacy regression target while its image
still builds: robots keep running it, and a regression there is still a
regression, but a green job is not a statement that upstream supports it. Kilted
moved from the first group to the second when upstream ended support (final sync
on November 30, 2026; end of life announced on December 1, 2026), as recorded in
[`references/engineering-principles.md`](../references/engineering-principles.md).
If a legacy image stops building for reasons outside this repository, record that
and decide whether to retire the job; do not edit the tests to keep it green.

## Gates retained

The runtime suite executes the repository Python tests (`tests/run_unit_tests.py`
runs them in four processes at once, each test file in one of them), generates all four
package types, compiles them with testing enabled, runs CTest and checks its
results. Each gtest the generator writes must be completed exactly once, without a
skip or a failure. The generated hardware test only creates its object. For the rest there is
`tests/hardware_consumer`, a second package that uses the installed hardware package: it
creates and extends the class, loads it through pluginlib, and compares the size of the class
with the one in the library. It then checks what happens to commands before, during and after
activation, and after a fault, through the `ResourceManager` of the installed `ros2_control`.
It starts no node and no controller manager. The suite then runs the generated Python tests,
validates both launch directories, and checks all seven QoS presets.
Stable distributions additionally run live node discovery and the
positive-control QoS mismatch/repair experiment.

Smoke tests launch the installed executables directly, assign unique node names,
and observe the graph through a separate rclpy node. No `ros2 run` wrapper or
CLI discovery daemon is involved. Both the exact graph name and a live owned
process are required. Process-group cleanup escalates from SIGINT to SIGTERM to
SIGKILL within bounded waits, including on failed discovery and interruption.
The runtime container's init reaps orphaned children; host cleanup removes the
owned container even after failure.

Generated fleet runtime checks use the shipped `scripts/launch_supervisor.py`
entry point. Its POSIX asyncio signal handler stays active through finalization,
preventing the default handler from raising `KeyboardInterrupt` between
dequeueing and executing a callback. Every trial still requires the supervisor to return zero
within 10 seconds and a zero-exit event for every started child. Diagnostic or
forced-cleanup exits cannot satisfy those assertions. Startup, parameter loading,
sibling isolation, discarded transition events, and rapid shutdown remain checked.

`check_launch_signals.py` injects SIGINT at that callback boundary using the
installed ROS signal manager. The raising-handler negative control must expose
the lost callback; the shipped supervisor must complete under the same injection.
The unit regression also delivers real SIGINT during handler installation and
requires exit 130 without starting the service. The installed CLI controls allow
10 seconds each for cold imports; their 40-second outer budget includes three
cases and signal controls. The fleet shutdown deadline remains 10 seconds.
Native `ros2 launch --show-args` checks
installed fleet discovery/imports separately. A passing supervised run does not
claim that native `ros2 launch` shutdown was fixed; see the
[execution guidance](../references/launch-system.md#supervisor-shutdown-stalls).

Rolling retains the pre-existing source-overlay workaround and explicit
rclcpp/rclpy initialization, node discovery, and QoS runtime exclusions. Its
interface and hardware object tests still run. Passing applicable Rolling gates
is not an L3 DDS claim, and the exclusions are not automatically waived.

## Evidence and interpretation

Each run writes to a new directory and prints its path. `ROS_TEST_LOG_DIR` sets the
parent directory; earlier runs in it are neither read nor deleted. A passing
reference run must also have a valid `gate-results.tsv` from its own container.
Other collected files are diagnostic: failing to copy one does not change the result.
CI uploads a separate `ros2-evidence-<distro>` artifact on success or failure.
It includes build/runtime logs, Docker and Buildx versions, image/container
inspection, an exit-code file, and, when the container reached those stages,
installed package versions, exact Rolling overlay revisions, and colcon logs.
A hard runner termination can prevent final cleanup or artifact upload; missing
evidence must not be treated as success.

The `Required test gates` job requires every declared Test-workflow dependency
to report success. Failure, cancellation, skip, or a missing result fails the
summary; a job with a matrix, such as the unit tests, succeeds only when each of its
jobs did. Client discovery is a separate workflow and must also be inspected for
the exact revision. Older commits keep their historical results; a later passing
commit does not retroactively validate an earlier one. A lone green check is not
evidence that all workflow suites ran.

Enumerate runs for the exact `head_sha` across **both** `push` and `pull_request`
events, including every page and relevant attempt. Inspect Test and Client
discovery in each event. An API limited to one event is not a complete CI
inventory. Preserve failed attempts when reporting reliability; a successful
rerun does not erase the first outcome.

Synthetic Docker transport and process-lifecycle regression tests do not execute
ROS, prove middleware behavior, or benchmark an AI model. The actual distro jobs
provide the corresponding execution evidence. Hardware behavior remains untested.

Sources: [Docker build drivers](https://docs.docker.com/build/builders/drivers/),
[Docker init process](https://docs.docker.com/reference/cli/docker/container/run/#init),
and [GNU timeout](https://www.gnu.org/software/coreutils/manual/html_node/timeout-invocation.html).

## Unit tests outside the containers

The `unit-tests` job of the Test workflow runs the repository Python tests on Python 3.10 to 3.14.
Each version is divided into three jobs (shards), and each shard into four processes:

```bash
python tests/run_unit_tests.py 4 --shard 1/3
python tests/run_unit_tests.py 4 --shard 2/3
python tests/run_unit_tests.py 4 --shard 3/3
```

- `tests/run_unit_tests.py` divides the test files that it finds, so a new file needs no entry. It
  gives the same shares on every machine. A shard that does not exist or has no file is an error.
  A large file can get its measured time in `SECONDS`, to keep the shares about equal.
- A shard has 8 minutes for the tests. When they do not fit, add a shard to the matrix and to the
  command; do not raise the limit.
- Each shard uploads `unit-evidence-<version>-<shard>`, also after a failure or a timeout: the
  output, the JUnit reports, the environment, and the coverage data.
- The `unit-coverage` job of the same version downloads these artifacts. First
  `tests/check_unit_evidence.py` requires every test file of the checkout in exactly one JUnit
  report, and coverage data for each process. Then the coverage data of that version is combined.
  The floor of 90 % applies to the total, to each hook validator and to the other modules that the
  workflow lists, for each version by itself. A shard alone has no floor.

Two jobs run on Windows. `windows-installer` runs its checks once with PowerShell 7 and once with
Windows PowerShell 5.1. `windows-files` runs the tests of the installer, the benchmark lock and the
replacement of files that `tests/run_windows_tests.py` lists. A test in that list that is renamed,
removed or skipped fails the job; after such a change, update the list.

## Offline XML schema validation

The network-isolated runtime still runs `ament_xmllint`. Generated `package.xml`
files reference `http://download.ros.org/schema/package_format3.xsd`. A pristine
container without this schema cannot validate those files offline; a successful
image build does not satisfy this runtime dependency.

The image now downloads `package_format3.xsd` **and** `package_common.xsd` from
ROS REP commit `11ca24a41f31480dfb9562ba99f2a5b93d3ebda5`, checks their SHA-256
hashes, and installs a catalog through `XML_CATALOG_FILES`. The catalog maps the
original HTTP/HTTPS schema identifiers to the local files. The generator and
its emitted manifests are unchanged. No schema validation or runtime network
isolation is disabled.

Before the suite, `tests/check_offline_xml.py` requires both `xmllint --nonet`
and `ament_xmllint` to accept a valid control and reject a manifest missing its
required license. A missing tool, failed positive control, accepted negative
control, or timed-out command fails. Newer ament versions may report that their
initial URL download failed before falling back to libxml's catalog; the actual
validation exit status, not that warning alone, determines the result.

Sources: [REP schema](https://github.com/ros-infrastructure/rep/blob/11ca24a41f31480dfb9562ba99f2a5b93d3ebda5/xsd/package_format3.xsd)
and [ament XML validation](https://github.com/ament/ament_lint/blob/rolling/ament_xmllint/ament_xmllint/main.py).
