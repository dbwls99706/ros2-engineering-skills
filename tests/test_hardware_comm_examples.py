"""Compile and run the communication examples of references/hardware-interface.md, section 7.

The C++ comes from the document unchanged; the tests add no header or member to it. Nothing
here opens a device:

- SerialTransport runs on a byte queue and a fake clock.
- CanBus compiles with the Linux headers. Its system calls go to recording functions
  (linker option --wrap).
- EtherCATBus runs on a fake bus behind tests/fixtures/hwi_comm_stub, which holds only names
  and types of SOEM 2.0.0.

Without g++/clang++ the compiler tests are skipped; a skip is not a pass.
"""

import re
import shutil
import subprocess
import sys

import pytest

from tests.doc_fences import ROOT, fences, strip_cpp

COMPILER = shutil.which('g++') or shutil.which('clang++')
needs_compiler = pytest.mark.skipif(COMPILER is None, reason='no C++ compiler')
linux_only = pytest.mark.skipif(not sys.platform.startswith('linux'), reason='the example is for Linux')
STUB = ROOT / 'tests' / 'fixtures' / 'hwi_comm_stub'


def example(name):
    """The one C++ block that defines this class."""
    found = [f.code for f in fences('cpp', files=['hardware-interface.md'])
             if re.search(rf'\bclass\s+{name}\b', strip_cpp(f.code))]
    assert len(found) == 1, f'expected one example of {name}, got {len(found)}'
    return found[0]


def _compile(tmp_path, code, *options):
    source, binary = tmp_path / 'example.cpp', tmp_path / 'example'
    source.write_text(code, encoding='utf-8')
    result = subprocess.run([COMPILER, '-std=c++17', '-Wall', '-Wextra', '-Werror', str(source), *options,
                             *(() if '-fsyntax-only' in options else ('-o', str(binary)))],
                            capture_output=True, text=True, timeout=180)
    assert result.returncode == 0, result.stderr[-3000:]
    return binary


def _report(binary):
    """The lines 'name: key=value ...' of a harness as {name: {key: int}}."""
    run = subprocess.run([str(binary)], capture_output=True, text=True, timeout=60)
    assert run.returncode == 0, f'exit status {run.returncode}: {run.stdout + run.stderr}'
    rows = (line.split(':', 1) for line in run.stdout.splitlines())
    return {name: {k: int(v) for k, v in (item.split('=') for item in values.split())} for name, values in rows}


# --- Serial ---

SERIAL_DEVICE = r'''
struct Frame { std::uint8_t sequence; int value; };
struct Serial
{
  std::optional<std::uint8_t> read_byte();
  std::ptrdiff_t write(const std::uint8_t * data, std::size_t size);
};
struct FrameParser
{
  void feed(std::uint8_t byte);
  bool has_frame() const;
  Frame extract_frame();
  std::vector<std::uint8_t> bytes;
};
struct Protocol
{
  std::optional<std::vector<std::uint8_t>> encode_position_commands(const std::vector<double> &, std::uint8_t);
};
'''

# Frames are {0xAA, sequence, value, checksum}. The clock moves only when the example asks for
# the time (1 us) or sleeps, so the results do not depend on the machine.
SERIAL_HARNESS = r'''
#include <cstdio>
#include <deque>
namespace std::chrono
{
struct fake_clock
{
  using duration = microseconds;
  using rep = duration::rep;
  using period = duration::period;
  using time_point = std::chrono::time_point<fake_clock>;
  static constexpr bool is_steady = true;
  static inline duration elapsed{0};
  static time_point now() { return time_point(elapsed += duration(1)); }
};
}
namespace std::this_thread
{
template<typename D> void fake_sleep_for(D d)
{
  std::chrono::fake_clock::elapsed += std::chrono::duration_cast<std::chrono::microseconds>(d);
}
}
#define steady_clock fake_clock
#define sleep_for fake_sleep_for
@CLASS@
struct Arrival { long at; std::uint8_t byte; };
static std::deque<Arrival> line;
static bool noise = false;
static int writes = 0;
static std::ptrdiff_t accept = 0;
static std::optional<std::vector<std::uint8_t>> encoded;

static long now() { return std::chrono::fake_clock::elapsed.count(); }

std::optional<std::uint8_t> Serial::read_byte()
{
  if (!line.empty() && line.front().at <= now()) {
    const auto byte = line.front().byte;
    line.pop_front();
    return byte;
  }
  return noise ? std::optional<std::uint8_t>(0x55) : std::nullopt;
}
std::ptrdiff_t Serial::write(const std::uint8_t *, std::size_t) { ++writes; return accept; }
static std::uint8_t checksum(std::uint8_t a, std::uint8_t b) { return static_cast<std::uint8_t>(a ^ b ^ 0x5A); }
void FrameParser::feed(std::uint8_t byte)
{
  bytes.push_back(byte);
  while (!bytes.empty() && (bytes[0] != 0xAA || (bytes.size() >= 4 && bytes[3] != checksum(bytes[1], bytes[2])))) {
    bytes.erase(bytes.begin());
  }
}
bool FrameParser::has_frame() const { return bytes.size() >= 4; }
Frame FrameParser::extract_frame()
{
  const Frame frame{bytes[1], bytes[2]};
  bytes.erase(bytes.begin(), bytes.begin() + 4);
  return frame;
}
std::optional<std::vector<std::uint8_t>> Protocol::encode_position_commands(const std::vector<double> &, std::uint8_t)
{
  return encoded;
}

static void arrive(long at, std::uint8_t sequence, std::uint8_t value, int from = 0, int to = 4)
{
  const std::uint8_t bytes[] = {0xAA, sequence, value, checksum(sequence, value)};
  for (int i = from; i < to; ++i) line.push_back({at, bytes[i]});
}
static void ask(SerialTransport & transport, const char * name, std::uint8_t sequence)
{
  const long start = now();
  const auto frame = transport.read_reply(sequence, std::chrono::milliseconds(10));
  std::printf("%s: value=%d waited=%ld\n", name, frame ? frame->value : -1, now() - start);
}
static void send(const char * name, std::optional<std::vector<std::uint8_t>> frame, std::ptrdiff_t accepted)
{
  using R = SerialTransport::WriteResult;
  SerialTransport transport;
  encoded = std::move(frame);
  accept = accepted;
  writes = 0;
  const R r = transport.write_commands({1.0, 2.0}, 7);
  std::printf("%s: accepted=%d encode=%d failed=%d partial=%d writes=%d\n", name, r == R::kAccepted,
    r == R::kEncodeFailed, r == R::kWriteFailed, r == R::kPartialWrite, writes);
}

int main()
{
  { SerialTransport t; arrive(now() + 3000, 1, 11); ask(t, "in_time", 1); }
  { SerialTransport t; ask(t, "silence", 1); }
  {
    SerialTransport t;
    arrive(now(), 1, 11, 0, 2);
    ask(t, "half_an_answer", 1);
    arrive(now(), 1, 11, 2, 4);
    arrive(now() + 500, 2, 22);
    ask(t, "after_the_other_half", 2);
  }
  {
    SerialTransport t;
    arrive(now(), 3, 33);
    ask(t, "only_an_old_answer", 4);
    arrive(now(), 4, 44);
    arrive(now(), 5, 55);
    ask(t, "old_answer_in_the_queue", 5);
  }
  {
    SerialTransport t;
    const std::uint8_t broken[] = {0xAA, 6, 60, 0};
    for (auto byte : broken) line.push_back({now(), byte});
    arrive(now(), 6, 66);
    ask(t, "after_a_bad_checksum", 6);
  }
  { SerialTransport t; noise = true; ask(t, "bytes_without_end", 1); }
  const std::vector<std::uint8_t> frame(10, 1);
  send("sent", frame, 10);
  send("cannot_encode", std::nullopt, 0);
  send("empty_frame", std::vector<std::uint8_t>(), 0);
  send("half_sent", frame, 4);
  send("none_sent", frame, 0);
  send("write_error", frame, -1);
  return 0;
}
'''


def _serial_parts():
    """(the includes, the class) of the example, to put the device code between them."""
    code = example('SerialTransport')
    split = re.search(r'^class\s+SerialTransport\b', code, re.M).start()
    return code[:split], code[split:]


@needs_compiler
def test_serial_example_compiles_with_its_own_headers(tmp_path):
    includes, body = _serial_parts()
    _compile(tmp_path, includes + SERIAL_DEVICE + body, '-fsyntax-only')


@pytest.fixture(scope='module')
def serial(tmp_path_factory):
    if COMPILER is None:
        pytest.skip('no C++ compiler')
    includes, body = _serial_parts()
    code = includes + SERIAL_HARNESS.replace('@CLASS@', SERIAL_DEVICE + body)
    return _report(_compile(tmp_path_factory.mktemp('serial'), code))


def test_a_serial_reply_belongs_to_its_request(serial):
    """A half frame, or a whole old frame, from before the timeout is not the new measurement."""
    assert serial['in_time']['value'] == 11
    assert serial['half_an_answer']['value'] == -1
    assert serial['after_the_other_half']['value'] == 22
    assert serial['only_an_old_answer']['value'] == -1
    assert serial['old_answer_in_the_queue']['value'] == 55
    assert serial['after_a_bad_checksum']['value'] == 66


def test_the_serial_read_waits_until_its_timeout_and_no_longer(serial):
    """Each of these reads asks for 10 ms. It polls, so it blocks the caller all that time."""
    assert 3000 <= serial['in_time']['waited'] < 4000
    for name in ('silence', 'half_an_answer', 'only_an_old_answer', 'bytes_without_end'):
        assert 10000 <= serial[name]['waited'] < 11000, name


@pytest.mark.parametrize('name, result, writes', [
    ('sent', 'accepted', 1), ('cannot_encode', 'encode', 0), ('empty_frame', 'encode', 0),
    ('half_sent', 'partial', 1), ('none_sent', 'failed', 1), ('write_error', 'failed', 1)])
def test_a_serial_write_reports_what_happened(serial, name, result, writes):
    row = dict(serial[name])
    assert row.pop('writes') == writes
    assert [key for key, value in row.items() if value] == [result]


def test_no_comment_calls_the_waiting_serial_read_non_blocking():
    """Only the byte read of the device can be non-blocking in an example that sleeps."""
    code = example('SerialTransport')
    assert 'sleep_for' in strip_cpp(code)
    claims = [line for line in code.splitlines() if re.search(r'//.*non-?blocking', line, re.I)]
    assert all('read_byte' in line for line in claims), claims


def _need_linux_compiler():
    if COMPILER is None or not sys.platform.startswith('linux'):
        pytest.skip('no C++ compiler, or not Linux')


# --- SocketCAN ---

CAN_CALLS = ('socket', 'fcntl', 'ioctl', 'bind', 'read', 'write', 'close')

CAN_HARNESS = r'''
#include <fcntl.h>

#include <cstdarg>
#include <cstdio>
#include <set>
#include <type_traits>
#include <utility>

static std::set<int> open_fds, blocking_fds;
static int next_fd = 100, opened = 0, bad_closes = 0, writes = 0, bound = 0;
static bool fail_socket = false, fail_ioctl = false, fail_bind = false;
static std::string asked;
static can_frame last{};
static ssize_t read_count = 0;
static int read_errno = 0;
static bool read_blocks = false;

extern "C" {
int __wrap_socket(int domain, int type, int protocol)
{
  if (fail_socket || domain != PF_CAN || !(type & SOCK_RAW) || protocol != CAN_RAW) return -1;
  ++opened;
  open_fds.insert(next_fd);
  if (!(type & SOCK_NONBLOCK)) blocking_fds.insert(next_fd);
  return next_fd++;
}
int __wrap_fcntl(int fd, int command, ...)
{
  va_list arguments;
  va_start(arguments, command);
  if (command == F_SETFL && (va_arg(arguments, int) & O_NONBLOCK)) blocking_fds.erase(fd);
  va_end(arguments);
  return 0;
}
int __wrap_ioctl(int, unsigned long request, ...)
{
  va_list arguments;
  va_start(arguments, request);
  ifreq * name = va_arg(arguments, ifreq *);
  va_end(arguments);
  asked = name->ifr_name;
  name->ifr_ifindex = 7;
  return fail_ioctl || request != SIOCGIFINDEX ? -1 : 0;
}
int __wrap_bind(int, const sockaddr * address, socklen_t)
{
  const sockaddr_can & can = *reinterpret_cast<const sockaddr_can *>(address);
  bound = can.can_ifindex;
  return fail_bind || can.can_family != AF_CAN ? -1 : 0;
}
int __wrap_close(int fd) { if (open_fds.erase(fd) == 0) { ++bad_closes; } return 0; }
ssize_t __wrap_write(int fd, const void * data, size_t size)
{
  if (open_fds.count(fd) == 0) { errno = EBADF; return -1; }
  ++writes;
  if (size != sizeof(last)) { errno = EINVAL; return -1; }
  std::memcpy(&last, data, sizeof(last));
  return static_cast<ssize_t>(size);
}
ssize_t __wrap_read(int fd, void * data, size_t)
{
  if (open_fds.count(fd) == 0) { errno = EBADF; return -1; }
  read_blocks = blocking_fds.count(fd) != 0;
  can_frame frame{};
  frame.can_id = 0x123;
  frame.can_dlc = 2;
  if (read_count > 0) std::memcpy(data, &frame, static_cast<size_t>(read_count));
  errno = read_errno;
  return read_count;
}
}

template<typename Bus> void move_it()
{
  if constexpr (std::is_move_constructible_v<Bus> && std::is_move_assignable_v<Bus>) {
    Bus first, third;
    first.init("can0");
    third.init("can1");
    Bus second(std::move(first));
    third = std::move(second);
  }
}
static void count(const char * name, bool result)
{
  std::printf("%s: ok=%d opened=%d open=%zu bad_closes=%d\n", name, result, opened, open_fds.size(), bad_closes);
  opened = bad_closes = 0;
}
static void receive(const char * name, CanBus & bus, ssize_t size, int error)
{
  using R = CanBus::ReadResult;
  read_count = size;
  read_errno = error;
  can_frame frame{};
  frame.can_id = 0x7FF;
  const R r = bus.receive(frame);
  std::printf("%s: frame=%d no_data=%d error=%d id=%u\n", name, r == R::kFrame, r == R::kNoData, r == R::kError,
    frame.can_id);
}

int main()
{
  static_assert(!std::is_copy_constructible_v<CanBus> && !std::is_copy_assignable_v<CanBus>,
    "a copy closes the socket twice");
  { CanBus never_opened; }
  count("never_opened", true);
  move_it<CanBus>();
  count("moved", true);
  {
    CanBus bus;
    count("first_init", bus.init("can0"));
    count("second_init", bus.init("can1"));
    std::printf("bound: index=%d right_name=%d\n", bound, asked == "can1");
    const std::string longest(IFNAMSIZ - 1, 'c');
    bus.init(longest);
    std::printf("longest_name: whole=%d\n", asked == longest);
    asked.clear();
    count("name_too_long", bus.init(longest + "c"));
    std::printf("shortened: asked=%d\n", !asked.empty());
    fail_socket = true; count("socket_fails", bus.init("can0")); fail_socket = false;
    fail_ioctl = true; count("ioctl_fails", bus.init("can0")); fail_ioctl = false;
    fail_bind = true; count("bind_fails", bus.init("can0")); fail_bind = false;
    can_frame frame{};
    std::printf("closed: sent=%d error=%d\n", bus.send(1, nullptr, 0),
      bus.receive(frame) == CanBus::ReadResult::kError);
    bus.init("can0");
    const std::uint8_t data[300] = {1, 2, 3, 4, 5, 6, 7, 8};
    for (std::size_t length : {0, 1, 8, 9, 255, 256, 257, 264}) {
      writes = 0;
      const bool sent = bus.send(0x123, data, length);
      std::printf("length_%zu: sent=%d writes=%d dlc=%d same=%d\n", length, sent, writes, writes ? last.can_dlc : -1,
        writes && last.can_id == 0x123 && std::memcmp(last.data, data, last.can_dlc) == 0);
    }
    writes = 0;
    const bool null_sent = bus.send(1, nullptr, 1);
    std::printf("null_data: sent=%d writes=%d\n", null_sent, writes);
    std::printf("null_without_data: sent=%d\n", bus.send(1, nullptr, 0));
    receive("a_frame", bus, sizeof(can_frame), 0);
    receive("nothing", bus, -1, EAGAIN);
    std::printf("idle_read: blocks=%d\n", read_blocks);
    receive("interface_down", bus, -1, ENETDOWN);
    receive("short_read", bus, 5, EAGAIN);
  }
  count("destroyed", true);
  return 0;
}
'''


@linux_only
@needs_compiler
@pytest.mark.parametrize('name', ['CanBus', 'EtherCATBus'])
def test_bus_example_compiles_on_its_own(tmp_path, name):
    _compile(tmp_path, example(name), '-fsyntax-only', '-I', str(STUB))


@pytest.fixture(scope='module')
def can(tmp_path_factory):
    _need_linux_compiler()
    wraps = ','.join(f'--wrap={call}' for call in CAN_CALLS)
    return _report(_compile(tmp_path_factory.mktemp('can'), example('CanBus') + CAN_HARNESS, f'-Wl,{wraps}'))


def test_can_closes_every_socket_exactly_once(can):
    assert all(row['bad_closes'] == 0 for row in can.values() if 'bad_closes' in row)
    assert can['first_init'] == {'ok': 1, 'opened': 1, 'open': 1, 'bad_closes': 0}
    assert can['second_init'] == {'ok': 1, 'opened': 1, 'open': 1, 'bad_closes': 0}
    assert can['bound'] == {'index': 7, 'right_name': 1}
    for name in ('socket_fails', 'ioctl_fails', 'bind_fails'):
        assert can[name]['ok'] == 0 and can[name]['open'] == 0, name
    assert can['closed'] == {'sent': 0, 'error': 1}
    assert can['never_opened']['open'] == can['moved']['open'] == can['destroyed']['open'] == 0


def test_can_does_not_shorten_an_interface_name(can):
    assert can['longest_name']['whole'] == 1
    assert can['name_too_long']['ok'] == 0
    assert can['shortened']['asked'] == 0


def test_can_checks_the_length_before_it_converts_it(can):
    for length in (0, 1, 8):
        assert can[f'length_{length}'] == {'sent': 1, 'writes': 1, 'dlc': length, 'same': 1}
    for length in (9, 255, 256, 257, 264):
        assert can[f'length_{length}'] == {'sent': 0, 'writes': 0, 'dlc': -1, 'same': 0}, length
    assert can['null_data'] == {'sent': 0, 'writes': 0}
    assert can['null_without_data'] == {'sent': 1}


def test_can_tells_no_data_from_an_error(can):
    assert can['idle_read'] == {'blocks': 0}, 'a blocking socket waits here instead of reporting no data'
    unchanged = 0x7FF
    assert can['a_frame'] == {'frame': 1, 'no_data': 0, 'error': 0, 'id': 0x123}
    assert can['nothing'] == {'frame': 0, 'no_data': 1, 'error': 0, 'id': unchanged}
    for name in ('interface_down', 'short_read'):
        assert can[name] == {'frame': 0, 'no_data': 0, 'error': 1, 'id': unchanged}, name


# --- EtherCAT ---

# The fake bus follows SOEM 2.0.0: outputs first, then inputs, then the mailbox status bytes,
# with entry 0 for the whole map (ec_config.c L1062-1293), and received inputs are copied even
# if the working counter is wrong (ec_main.c L2617-2634).
ETHERCAT_HARNESS = r'''
#include <algorithm>
#include <cstdio>
#include <functional>
#include <limits>
#include <memory>
#include <set>

struct Device { std::uint32_t vendor, product, revision; int obits, ibits, ostart = 0, istart = 0, mailbox = 1; };
struct Bus
{
  std::vector<Device> devices{{0x11, 0x22, 0x33, 24, 56}, {0x11, 0x44, 0x55, 16, 0}, {0x77, 0x88, 0x99, 0, 16}};
  int init_result = 1, send_result = 1, counter_error = 0, extra_bytes = 0;
  bool no_frame = false, safe_op = true, op = true, op_needs_data = true;
  int error_flag = 0;
  int opened = 0, closed = 0, sends = 0, receives = 0, op_requests = 0, sends_at_request = 0, requested = 0;
  int timeout = 0;
  std::uint8_t * map = nullptr;
  std::set<int> seen;  // Values sent as the first output byte
  std::size_t output_size = 0;
  std::vector<std::uint8_t> sent, inputs = std::vector<std::uint8_t>(9);
};
static Bus bus;

extern "C" {
int ecx_init(ecx_contextt *, const char *) { ++bus.opened; return bus.init_result; }
void ecx_close(ecx_contextt *) { ++bus.closed; }
int ecx_config_init(ecx_contextt * c)
{
  c->slavecount = static_cast<int>(bus.devices.size());
  for (int i = 0; i < c->slavecount; ++i) {
    ec_slavet & s = c->slavelist[i + 1];
    s = ec_slavet{};
    s.eep_man = bus.devices[i].vendor;
    s.eep_id = bus.devices[i].product;
    s.eep_rev = bus.devices[i].revision;
  }
  return c->slavecount;
}
int ecx_config_map_group(ecx_contextt * c, void * io_map, uint8 group)
{
  if (group != 0) return 0;  // Every slave is in group 0
  bus.map = static_cast<std::uint8_t *>(io_map);
  std::size_t at = 0;
  c->grouplist[0].outputsWKC = c->grouplist[0].inputsWKC = 0;
  for (int i = 0; i < c->slavecount; ++i) {
    ec_slavet & s = c->slavelist[i + 1];
    s.Obits = static_cast<uint16>(bus.devices[i].obits);
    s.Obytes = s.Obits > 7 ? (s.Obits + 7) / 8 : 0;
    s.Ostartbit = static_cast<uint8>(bus.devices[i].ostart);
    if (s.Obits) { s.outputs = bus.map + at; at += (s.Obits + 7) / 8; ++c->grouplist[0].outputsWKC; }
  }
  bus.output_size = at;
  for (int i = 0; i < c->slavecount; ++i) {
    ec_slavet & s = c->slavelist[i + 1];
    s.Ibits = static_cast<uint16>(bus.devices[i].ibits);
    s.Ibytes = s.Ibits > 7 ? (s.Ibits + 7) / 8 : 0;
    s.Istartbit = static_cast<uint8>(bus.devices[i].istart);
    if (s.Ibits) { s.inputs = bus.map + at; at += (s.Ibits + 7) / 8; ++c->grouplist[0].inputsWKC; }
  }
  ec_slavet & all = c->slavelist[0];
  all.outputs = bus.map;
  all.inputs = bus.map + bus.output_size;
  all.Obytes = static_cast<uint32>(bus.output_size);
  all.Ibytes = static_cast<uint32>(at - bus.output_size);
  for (const Device & device : bus.devices) at += static_cast<std::size_t>(device.mailbox);
  return static_cast<int>(at) + bus.extra_bytes;
}
int ecx_writestate(ecx_contextt * c, uint16 slave)
{
  if (slave != 0) return 1;  // Reaches one slave only
  bus.requested = c->slavelist[0].state;
  if (bus.requested == EC_STATE_OPERATIONAL) { ++bus.op_requests; bus.sends_at_request = bus.sends; }
  return 1;
}
uint16 ecx_statecheck(ecx_contextt * c, uint16 slave, uint16 wanted, int)
{
  int state = bus.safe_op ? EC_STATE_SAFE_OP : EC_STATE_PRE_OP;
  const bool fed = bus.sends_at_request > 0 && bus.sends > bus.sends_at_request;
  if (bus.requested == EC_STATE_OPERATIONAL && bus.op && (fed || !bus.op_needs_data)) state = EC_STATE_OPERATIONAL;
  c->slavelist[slave].state = static_cast<uint16>(state | (state == wanted ? bus.error_flag : 0));
  return static_cast<uint16>(state);
}
int ecx_send_processdata(ecx_contextt *)
{
  ++bus.sends;
  bus.sent.assign(bus.map, bus.map + bus.output_size);
  if (!bus.sent.empty()) bus.seen.insert(bus.sent[0]);
  return bus.send_result;
}
int ecx_receive_processdata(ecx_contextt * c, int timeout)
{
  ++bus.receives;
  bus.timeout = timeout;
  if (bus.no_frame) return EC_NOFRAME;
  std::copy(bus.inputs.begin(), bus.inputs.end(), bus.map + bus.output_size);
  return 2 * c->grouplist[0].outputsWKC + c->grouplist[0].inputsWKC + bus.counter_error;
}
}

using X = EtherCATBus::Exchange;
static const std::vector<ExpectedSlave> three{
  {0x11, 0x22, 0x33, 3, 7}, {0x11, 0x44, 0x55, 2, 0}, {0x77, 0x88, 0x99, 0, 2}};

static void start(const char * name, std::function<void()> change = [] {}, std::vector<ExpectedSlave> expected = three,
  const std::string & interface = "eth_test")
{
  bus = Bus();
  change();
  bool ready = false, running = false;
  {
    auto master = std::make_unique<EtherCATBus>(expected);
    ready = master->init(interface);
    if (ready) running = master->enter_operational();
    std::printf("%s: ready=%d running=%d still_open=%d", name, ready, running, bus.opened - bus.closed);
  }
  std::printf(" sends=%d op_requests=%d opened=%d closed=%d\n", bus.sends, bus.op_requests, bus.opened, bus.closed);
}
static void cycle(const char * name, EtherCATBus & master)
{
  const int sends = bus.sends, receives = bus.receives;
  const X r = master.exchange(500);
  std::printf("%s: ok=%d send=%d frame=%d counter=%d sends=%d receives=%d timeout=%d input=%d\n", name, r == X::kOk,
    r == X::kSendFailed, r == X::kNoFrame, r == X::kWrongWorkingCounter, bus.sends - sends, bus.receives - receives,
    bus.timeout, master.read_input<std::uint8_t>(1, 0).value_or(255));
}

int main()
{
  static_assert(!std::is_copy_constructible_v<EtherCATBus> && !std::is_copy_assignable_v<EtherCATBus>,
    "a copy closes the bus twice and keeps pointers into the other object");
  start("good");
  start("good_without_data_demand", [] { bus.op_needs_data = false; });
  start("no_adapter", [] { bus.init_result = 0; });
  start("no_slave", [] { bus.devices.clear(); });
  start("no_slave_expected", [] { bus.devices.clear(); }, {});
  start("one_missing", [] { bus.devices.pop_back(); });
  start("one_extra", [] { bus.devices.push_back(bus.devices[0]); });
  start("extra_coupler", [] { bus.devices.push_back({5, 6, 7, 0, 0, 0, 0, 0}); });
  start("other_vendor", [] { bus.devices[1].vendor = 0x12; });
  start("other_product", [] { bus.devices[1].product = 0x45; });
  start("other_revision", [] { bus.devices[1].revision = 0x56; });
  start("other_order", [] { std::swap(bus.devices[0], bus.devices[1]); });
  start("other_output_size", [] { bus.devices[0].obits = 16; });
  start("other_input_size", [] { bus.devices[0].ibits = 64; });
  start("other_direction", [] { std::swap(bus.devices[1].obits, bus.devices[1].ibits); });
  start("single_bits", [] { bus.devices[1].obits = 4; }, {three[0], {0x11, 0x44, 0x55, 1, 0}, three[2]});
  start("ignored_bits", [] { bus.devices[1].ibits = 4; });
  start("odd_bits", [] { bus.devices[1].obits = 12; });
  start("output_inside_a_byte", [] { bus.devices[1].ostart = 4; });
  start("input_inside_a_byte", [] { bus.devices[2].istart = 4; });
  start("larger_map", [] { bus.extra_bytes = 1; });
  start("nothing_to_exchange", [] { bus.devices = {{1, 2, 3, 0, 0}}; }, {{1, 2, 3, 0, 0}});
  start("name_too_long", [] {}, three, std::string(IFNAMSIZ, 'e'));
  start("no_safe_op", [] { bus.safe_op = false; });
  start("safe_op_with_error", [] { bus.error_flag = EC_STATE_ERROR; });
  start("no_op", [] { bus.op = false; });
  start("op_without_counter", [] { bus.counter_error = -1; });
  start("op_without_frame", [] { bus.no_frame = true; });

  bus = Bus();
  auto master = std::make_unique<EtherCATBus>(three);
  const bool early = master->enter_operational() || master->exchange() != X::kSendFailed ||
    master->write_output<std::uint8_t>(1, 0, 1);
  std::printf("before_init: worked=%d sends=%d\n", early, bus.sends);
  master->init("eth_test");
  std::printf("before_exchange: read=%d\n", master->read_input<std::uint8_t>(1, 0).has_value());
  master->enter_operational();
  bus.inputs = {1, 0x78, 0x56, 0x34, 0x12, 6, 7, 0xFE, 0xFF};
  cycle("cycle", *master);
  const auto & m = *master;
  const std::size_t huge = std::numeric_limits<std::size_t>::max();
  std::printf("values: unaligned=%d last=%d other_slave=%d\n", m.read_input<std::int32_t>(1, 1) == 0x12345678,
    m.read_input<std::uint8_t>(1, 6) == 7, m.read_input<std::int16_t>(3, 0) == -2);
  std::printf("refused_reads: past_end=%d behind=%d wraps=%d slave_0=%d slave_4=%d output_only=%d\n",
    m.read_input<std::int32_t>(1, 4).has_value(), m.read_input<std::uint8_t>(1, 7).has_value(),
    m.read_input<std::int32_t>(1, huge - 1).has_value(), m.read_input<std::uint8_t>(0, 0).has_value(),
    m.read_input<std::uint8_t>(4, 0).has_value(), m.read_input<std::uint8_t>(2, 0).has_value());
  const int sends = bus.sends;
  const bool wrote = master->write_output<std::int16_t>(1, 1, 0x0203) && master->write_output<std::uint8_t>(2, 1, 9);
  std::printf("writes: done=%d sends=%d\n", wrote, bus.sends - sends);
  std::printf("refused_writes: past_end=%d wraps=%d slave_0=%d slave_4=%d input_only=%d\n",
    master->write_output<std::int32_t>(1, 0, -1), master->write_output<std::int32_t>(1, huge - 1, -1),
    master->write_output<std::uint8_t>(0, 0, 1), master->write_output<std::uint8_t>(4, 0, 1),
    master->write_output<std::uint8_t>(3, 0, 1));
  bus.inputs[0] = 2;
  cycle("next_cycle", *master);
  std::printf("wire: right=%d\n", bus.sent == std::vector<std::uint8_t>({0, 3, 2, 0, 9}));
  bus.inputs[0] = 3;
  bus.send_result = 0; cycle("send_fails", *master); bus.send_result = 1;
  bus.no_frame = true; cycle("no_answer", *master); bus.no_frame = false;
  bus.counter_error = -1; cycle("counter_low", *master);
  bus.counter_error = 1; cycle("counter_high", *master); bus.counter_error = 0;
  cycle("recovered", *master);
  // Activated again, still in OP: only the targets written just before may go out
  master->write_output<std::uint8_t>(1, 0, 90);
  bus.seen.clear();
  const bool active = master->enter_operational();
  std::printf("activated_again: ok=%d targets=%zu new=%zu\n", active, bus.seen.size(), bus.seen.count(90));
  const bool again = master->init("eth_test");
  std::printf("second_init: ready=%d open=%d\n", again, bus.opened - bus.closed);
  master->close();
  master->close();
  cycle("closed", *master);
  std::printf("after_close: open=%d wrote=%d last_request=%d\n", bus.opened - bus.closed,
    master->write_output<std::uint8_t>(1, 0, 1), bus.requested);
  master.reset();
  std::printf("destroyed: open=%d\n", bus.opened - bus.closed);
  return 0;
}
'''

WRONG_BUS = ('no_slave', 'no_slave_expected', 'one_missing', 'one_extra', 'extra_coupler', 'other_vendor',
             'other_product', 'other_revision', 'other_order')
WRONG_PDO = ('other_output_size', 'other_input_size', 'other_direction', 'single_bits', 'ignored_bits', 'odd_bits',
             'output_inside_a_byte', 'input_inside_a_byte', 'larger_map', 'nothing_to_exchange')


@pytest.fixture(scope='module')
def ethercat(tmp_path_factory):
    """x86 also reads and writes unaligned values through a cast pointer; here such an access ends the program."""
    _need_linux_compiler()
    return _report(_compile(tmp_path_factory.mktemp('ethercat'), example('EtherCATBus') + ETHERCAT_HARNESS,
                            '-I', str(STUB), '-fsanitize=alignment', '-fsanitize-undefined-trap-on-error'))


def test_ethercat_reaches_op_only_with_process_data(ethercat):
    for name in ('good', 'good_without_data_demand'):
        row = ethercat[name]
        assert row['ready'] == row['running'] == row['still_open'] == row['op_requests'] == 1, name
        assert row['sends'] > 0 and row['closed'] == 1, name


@pytest.mark.parametrize('name', WRONG_BUS + WRONG_PDO + ('no_adapter', 'name_too_long', 'no_safe_op',
                                                          'safe_op_with_error'))
def test_ethercat_sends_nothing_to_an_unexpected_bus(ethercat, name):
    """No process data and no OP request before the slaves, their order and their PDOs are right."""
    row = ethercat[name]
    assert row['ready'] == row['sends'] == row['op_requests'] == 0
    assert row['still_open'] == 0 and row['opened'] == row['closed'], 'a failed start must close the bus once'


def test_ethercat_opens_no_adapter_for_a_request_that_cannot_work(ethercat):
    assert ethercat['no_slave_expected']['opened'] == ethercat['name_too_long']['opened'] == 0


@pytest.mark.parametrize('name', ['no_op', 'op_without_counter', 'op_without_frame'])
def test_ethercat_closes_when_op_is_not_reached(ethercat, name):
    row = ethercat[name]
    assert row['ready'] == 1 and row['running'] == 0
    assert row['still_open'] == 0 and row['closed'] == 1


def test_ethercat_exchanges_once_and_reports_each_failure(ethercat):
    for name, result, value in (('cycle', 'ok', 1), ('next_cycle', 'ok', 2), ('send_fails', 'send', 255),
                                ('no_answer', 'frame', 255), ('counter_low', 'counter', 255),
                                ('counter_high', 'counter', 255), ('recovered', 'ok', 3)):
        row = ethercat[name]
        assert [key for key in ('ok', 'send', 'frame', 'counter') if row[key]] == [result], name
        assert row['input'] == value, f'{name}: an input of an earlier cycle is not a new measurement'
        assert row['sends'] == 1 and row['receives'] <= 1, name
    assert ethercat['cycle']['receives'] == 1 and ethercat['cycle']['timeout'] == 500


def test_ethercat_pdo_access_stays_inside_the_slave(ethercat):
    assert ethercat['before_exchange'] == {'read': 0}
    assert ethercat['values'] == {'unaligned': 1, 'last': 1, 'other_slave': 1}
    assert ethercat['writes'] == {'done': 1, 'sends': 0}
    assert ethercat['wire'] == {'right': 1}
    for name in ('refused_reads', 'refused_writes'):
        assert not any(ethercat[name].values()), ethercat[name]


def test_ethercat_activation_sends_the_targets_written_before_it(ethercat):
    assert ethercat['activated_again'] == {'ok': 1, 'targets': 1, 'new': 1}


def test_ethercat_works_only_while_it_is_open(ethercat):
    assert ethercat['before_init'] == {'worked': 0, 'sends': 0}
    assert ethercat['second_init'] == {'ready': 1, 'open': 1}
    assert ethercat['closed']['send'] == 1 and ethercat['closed']['sends'] == 0
    init_state = 1
    assert ethercat['after_close'] == {'open': 0, 'wrote': 0, 'last_request': init_state}
    assert ethercat['destroyed'] == {'open': 0}
