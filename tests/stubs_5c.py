"""Stub include trees for compiling reference C/C++ blocks without ROS.

Each tree holds only the headers that exist at a distro's release tag, with the
overload sets that decide whether a block compiles there. Facts come from
tests/fixtures/upstream_5c.json (cpp_headers) and the tag-pinned files it cites:
  * message_filters subscriber: rmw_qos_profile_t only on Humble/Jazzy
    (4.3.20, 4.11.18 subscriber.h), rmw deprecated plus rclcpp::QoS on Kilted
    (7.1.12 subscriber.hpp L125-149), rclcpp::QoS only on Lyrical/Rolling
    (7.4.4 subscriber.hpp L154-172); the .h headers are 404 at 7.4.4 and 8.1.0.
  * tf2_ros CreateTimerROS/MessageFilter: per-interface constructors up to
    0.41.10, both (old ones [[deprecated]]) at 0.45.12, NodeInterfaces only at
    0.47.0; tf2_ros .h headers are 404 at 0.47.0.
  * cv_bridge: cv_bridge.h only at 3.2.1, cv_bridge.hpp only at 4.1.0/5.0.0.
  * diagnostic_updater publisher.hpp 4.2.7 L81-200 (same at 4.0.7..4.5.7).
  * MoveIt TOTG/MoveGroupInterface 2.5.10 and 2.12.4 signatures.
  * image_transport create_publisher/create_subscription: a node pointer with
    rmw_qos_profile_t up to 6.1.4, both forms (the pointer one [[deprecated]]) at
    6.4.11, NodeInterfaces with rclcpp::QoS only at 7.1.0.
  * CvImage::toImageMsg (packed rows), getCvType and the size check of toCvCopy as
    in cv_bridge.cpp 4.1.0, on a cv::Mat that holds only 8-bit pixels.
Everything else is permissive: it only has to accept what the blocks use.
"""

import json
import re
from pathlib import Path

from tests.doc_fences import fences, strip_cpp

FIXTURE = json.loads((Path(__file__).resolve().parent / 'fixtures' / 'upstream_5c.json').read_text(encoding='utf-8'))
DISTROS = ('humble', 'jazzy', 'kilted', 'lyrical', 'rolling')

_RCLCPP = r'''#pragma once
#include <chrono>
#include <cstddef>
#include <cstdint>
#include <cstdio>
#include <functional>
#include <limits>
#include <memory>
#include <string>
#include <utility>
#include <vector>
#include <rclcpp/version.h>
typedef struct { int reliability; } rmw_qos_profile_t;
static const rmw_qos_profile_t rmw_qos_profile_sensor_data = {2};
static const rmw_qos_profile_t rmw_qos_profile_default = {1};
namespace builtin_interfaces { namespace msg { struct Time { int32_t sec{0}; uint32_t nanosec{0}; }; } }
namespace std_msgs { namespace msg { struct Header { builtin_interfaces::msg::Time stamp; std::string frame_id; }; } }
namespace rclcpp {
struct QoS {
  QoS(size_t depth) : depth_(depth) {}
  QoS & reliable() { return *this; }
  QoS & best_effort() { return *this; }
  QoS & transient_local() { return *this; }
  size_t depth_;
};
struct SensorDataQoS : QoS { SensorDataQoS() : QoS(5) {} };
struct Time {
  Time() = default;
  Time(const builtin_interfaces::msg::Time & t) : ns_(t.sec * 1000000000LL + t.nanosec) {}
  double seconds() const { return ns_ / 1e9; }
  operator builtin_interfaces::msg::Time() const
  { return {static_cast<int32_t>(ns_ / 1000000000), static_cast<uint32_t>(ns_ % 1000000000)}; }
  int64_t ns_{0};
};
struct Clock { using SharedPtr = std::shared_ptr<Clock>; Time now() { return Time(); } };
struct Logger {};
struct CallbackGroup { using SharedPtr = std::shared_ptr<CallbackGroup>; };
namespace node_interfaces {
struct NodeBaseInterface { using SharedPtr = std::shared_ptr<NodeBaseInterface>; };
struct NodeTimersInterface { using SharedPtr = std::shared_ptr<NodeTimersInterface>; };
struct NodeLoggingInterface { using SharedPtr = std::shared_ptr<NodeLoggingInterface>; };
struct NodeClockInterface { using SharedPtr = std::shared_ptr<NodeClockInterface>; };
#if RCLCPP_VERSION_MAJOR >= 21
template<class ... Ifaces>
struct NodeInterfaces {
  template<class NodeT>
  NodeInterfaces(NodeT & node) { (void)node; }  // NOLINT: implicit, as in rclcpp
};
#endif
}  // namespace node_interfaces
template<class M> struct Publisher { using SharedPtr = std::shared_ptr<Publisher>; void publish(const M &) {} };
template<class M> struct Subscription {
  using SharedPtr = std::shared_ptr<Subscription>;
  template<class CB> explicit Subscription(CB &&) {}
};
struct TimerBase { using SharedPtr = std::shared_ptr<TimerBase>; };
class Node {
public:
  explicit Node(const std::string &) {}
  virtual ~Node() = default;
  Clock::SharedPtr get_clock() { return std::make_shared<Clock>(); }
  Logger get_logger() const { return Logger(); }
  node_interfaces::NodeBaseInterface::SharedPtr get_node_base_interface() { return nullptr; }
  node_interfaces::NodeTimersInterface::SharedPtr get_node_timers_interface() { return nullptr; }
  node_interfaces::NodeLoggingInterface::SharedPtr get_node_logging_interface() { return nullptr; }
  node_interfaces::NodeClockInterface::SharedPtr get_node_clock_interface() { return nullptr; }
  template<class M> typename Publisher<M>::SharedPtr create_publisher(const std::string &, const QoS &)
  { return std::make_shared<Publisher<M>>(); }
  template<class D, class CB> TimerBase::SharedPtr create_wall_timer(D, CB &&)
  { return std::make_shared<TimerBase>(); }
  template<class M, class CB> typename Subscription<M>::SharedPtr create_subscription(
    const std::string &, const QoS &, CB && callback)
  { return std::make_shared<Subscription<M>>(std::forward<CB>(callback)); }
};
inline void init(int, char **) {}
template<class T> void spin(T) {}
inline void shutdown() {}
}  // namespace rclcpp
#define RCLCPP_INFO(logger, ...) ((void)(logger))
#define RCLCPP_WARN(logger, ...) ((void)(logger))
#define RCLCPP_ERROR(logger, ...) ((void)(logger))
'''

_MSG = r'''#pragma once
#include <memory>
#include <string>
#include <vector>
#include <rclcpp/rclcpp.hpp>
namespace {ns} {{ namespace msg {{
struct {name} {{
  using SharedPtr = std::shared_ptr<{name}>;
  using ConstSharedPtr = std::shared_ptr<const {name}>;
  std_msgs::msg::Header header;
{fields}
}};
}} }}
'''

_MESSAGES = {
    'sensor_msgs/msg/point_cloud2.hpp': ('sensor_msgs', 'PointCloud2', ''),
    'sensor_msgs/msg/image.hpp': ('sensor_msgs', 'Image',
                                  '  uint32_t height{0}, width{0};\n  std::string encoding;\n'
                                  '  uint8_t is_bigendian{0};\n  uint32_t step{0};\n  std::vector<uint8_t> data;'),
    'sensor_msgs/msg/camera_info.hpp': ('sensor_msgs', 'CameraInfo', ''),
    'sensor_msgs/msg/laser_scan.hpp': ('sensor_msgs', 'LaserScan', ''),
    'sensor_msgs/msg/joint_state.hpp': ('sensor_msgs', 'JointState',
                                        '  std::vector<std::string> name;\n  std::vector<double> position;\n'
                                        '  std::vector<double> velocity;\n  std::vector<double> effort;'),
    'geometry_msgs/msg/transform_stamped.hpp': ('geometry_msgs', 'TransformStamped', '  std::string child_frame_id;'),
}

_MF_SUBSCRIBER = r'''#pragma once
#include <string>
#include <rclcpp/rclcpp.hpp>
namespace message_filters {
template<class M>
class Subscriber {
public:
  Subscriber() = default;
#if MF_RMW_DEFAULT
  template<class N>
  Subscriber(N * node, const std::string & topic, const rmw_qos_profile_t qos = rmw_qos_profile_default)
  { subscribe(node, topic, qos); }
  template<class N> void subscribe(N *, const std::string &, const rmw_qos_profile_t = rmw_qos_profile_default) {}
#endif
#if MF_RMW_DEPRECATED
  template<class N> [[deprecated("use rclcpp::QoS instead of rmw_qos_profile_t")]]
  Subscriber(N *, const std::string &, const rmw_qos_profile_t) {}
  template<class N> [[deprecated("use rclcpp::QoS instead of rmw_qos_profile_t")]]
  void subscribe(N *, const std::string &, const rmw_qos_profile_t) {}
#endif
#if MF_QOS
  template<class N> Subscriber(N *, const std::string &, const rclcpp::QoS &) {}
  template<class N> void subscribe(N *, const std::string &, const rclcpp::QoS &) {}
#endif
};
}  // namespace message_filters
'''

_MF_SYNC = r'''#pragma once
#include <cstdint>
#include <message_filters/subscriber.hpp>
namespace message_filters {
namespace sync_policies {
template<class M0, class M1> struct ApproximateTime { explicit ApproximateTime(uint32_t) {} };
}
template<class Policy>
class Synchronizer {
public:
  template<class F0, class F1> Synchronizer(const Policy &, F0 &, F1 &) {}
  template<class ... A> void registerCallback(A && ...) {}
};
// time_synchronizer: 4.3.20 / 4.11.18 time_synchronizer.h L115 (F0 &, F1 &, queue) and L170
// (queue); 7.1.12 .hpp L91 (queue, Fs &...) with L98-99 the deprecated (F0 &, F1 &, queue);
// 7.4.4 L91 and 8.1.0 L88-94 (queue, Fs &...) only. connectInput is in every release.
template<class M0, class M1>
class TimeSynchronizer {
public:
#if MF_TS_LEGACY
  template<class F0, class F1> MF_TS_LEGACY_ATTR TimeSynchronizer(F0 &, F1 &, uint32_t) {}
#endif
#if MF_TS_QUEUE_ONLY
  explicit TimeSynchronizer(uint32_t) {}
#endif
#if MF_TS_VARIADIC
  template<class ... Fs> explicit TimeSynchronizer(uint32_t, Fs & ...) {}
#endif
  template<class ... Fs> void connectInput(Fs & ...) {}
  template<class ... A> void registerCallback(A && ...) {}
};
}  // namespace message_filters
'''

_TF2_BUFFER = r'''#pragma once
#include <memory>
#include <stdexcept>
#include <string>
#include <rclcpp/rclcpp.hpp>
#include <geometry_msgs/msg/transform_stamped.hpp>
namespace tf2 { struct TransformException : std::runtime_error { using std::runtime_error::runtime_error; }; }
namespace tf2_ros {
struct CreateTimerInterface {
  using SharedPtr = std::shared_ptr<CreateTimerInterface>;
  virtual ~CreateTimerInterface() = default;
};
class Buffer {
public:
  explicit Buffer(rclcpp::Clock::SharedPtr) {}
  void setCreateTimerInterface(CreateTimerInterface::SharedPtr) {}
  geometry_msgs::msg::TransformStamped lookupTransform(
    const std::string &, const std::string &, const rclcpp::Time &) const { return {}; }
};
}  // namespace tf2_ros
'''

_TF2_LISTENER = r'''#pragma once
#include <tf2_ros/buffer.hpp>
namespace tf2_ros { class TransformListener { public: explicit TransformListener(Buffer &) {} }; }
'''

_TF2_TIMER = r'''#pragma once
#include <tf2_ros/buffer.hpp>
namespace tf2_ros {
class CreateTimerROS : public CreateTimerInterface {
public:
#if TF2_NODE_INTERFACES
  using RequiredInterfaces = rclcpp::node_interfaces::NodeInterfaces<
    rclcpp::node_interfaces::NodeBaseInterface, rclcpp::node_interfaces::NodeTimersInterface>;
  CreateTimerROS(RequiredInterfaces, rclcpp::CallbackGroup::SharedPtr = nullptr) {}
#endif
#if TF2_PER_INTERFACE
  TF2_PER_INTERFACE_ATTR
  CreateTimerROS(rclcpp::node_interfaces::NodeBaseInterface::SharedPtr,
                 rclcpp::node_interfaces::NodeTimersInterface::SharedPtr,
                 rclcpp::CallbackGroup::SharedPtr = nullptr) {}
#endif
};
}  // namespace tf2_ros
'''

_TF2_FILTER = r'''#pragma once
#include <chrono>
#include <cstdint>
#include <string>
#include <tf2_ros/buffer.hpp>
namespace tf2_ros {
template<class M, class BufferT = Buffer>
class MessageFilter {
public:
#if TF2_NODE_INTERFACES
  using RequiredInterfaces = rclcpp::node_interfaces::NodeInterfaces<
    rclcpp::node_interfaces::NodeLoggingInterface, rclcpp::node_interfaces::NodeClockInterface>;
  template<class F, typename TimeRepT = int64_t, typename TimeT = std::nano>
  MessageFilter(F &, BufferT &, const std::string &, uint32_t, RequiredInterfaces,
                std::chrono::duration<TimeRepT, TimeT> = std::chrono::duration<TimeRepT, TimeT>::max()) {}
#endif
#if TF2_PER_INTERFACE
  template<class F, typename TimeRepT = int64_t, typename TimeT = std::nano>
  TF2_PER_INTERFACE_ATTR
  MessageFilter(F &, BufferT &, const std::string &, uint32_t,
                const rclcpp::node_interfaces::NodeLoggingInterface::SharedPtr &,
                const rclcpp::node_interfaces::NodeClockInterface::SharedPtr &,
                std::chrono::duration<TimeRepT, TimeT> = std::chrono::duration<TimeRepT, TimeT>::max()) {}
#endif
  template<class C> void registerCallback(void (C::*)(typename M::ConstSharedPtr), C *) {}
};
}  // namespace tf2_ros
'''

_TF2_SENSOR = r'''#pragma once
#include <sensor_msgs/msg/point_cloud2.hpp>
#include <geometry_msgs/msg/transform_stamped.hpp>
namespace tf2 {
inline void doTransform(const sensor_msgs::msg::PointCloud2 &, sensor_msgs::msg::PointCloud2 &,
                        const geometry_msgs::msg::TransformStamped &) {}
}
'''

_OPENCV = r'''#pragma once
#include <cstddef>
#include <cstdint>
#include <memory>
#include <vector>
enum { CV_8UC1 = 0, CV_8UC3 = 16 };
namespace cv {
struct Mat {
  Mat() = default;
  Mat(int r, int c, int t)
  : rows(r), cols(c), type_(t), step(c * elemSize()), store_(std::make_shared<std::vector<uint8_t>>(r * step)),
    data(store_->data()) {}
  Mat(int r, int c, int t, uint8_t * pixels, size_t row_step)
  : rows(r), cols(c), type_(t), step(row_step), data(pixels) {}
  int type() const { return type_; }
  size_t elemSize() const { return type_ == CV_8UC3 ? 3 : 1; }
  uint8_t * ptr(int row) const { return data + row * step; }
  int rows{0}, cols{0}, type_{0};
  size_t step{0};
  std::shared_ptr<std::vector<uint8_t>> store_;
  uint8_t * data{nullptr};
};
struct Size { Size(int, int) {} };
inline void GaussianBlur(const Mat & in, Mat & out, Size, double) { out = in; }
}  // namespace cv
'''

_CV_BRIDGE = r'''#pragma once
#include <algorithm>
#include <memory>
#include <stdexcept>
#include <string>
#include <opencv2/opencv.hpp>
#include <sensor_msgs/msg/image.hpp>
namespace cv_bridge {
struct Exception : std::runtime_error { using std::runtime_error::runtime_error; };
inline int getCvType(const std::string & encoding)
{
  if (encoding == "bgr8" || encoding == "rgb8") { return CV_8UC3; }
  if (encoding == "mono8") { return CV_8UC1; }
  throw Exception("Unrecognized image encoding [" + encoding + "]");
}
struct CvImage {
  CvImage() = default;
  CvImage(const std_msgs::msg::Header & h, const std::string & e, const cv::Mat & m = cv::Mat())
  : header(h), encoding(e), image(m) {}
  void toImageMsg(sensor_msgs::msg::Image & msg) const
  {
    msg.header = header; msg.encoding = encoding; msg.height = image.rows; msg.width = image.cols;
    msg.step = image.cols * image.elemSize();
    msg.data.resize(static_cast<size_t>(msg.step) * msg.height);
    for (int y = 0; y < image.rows; ++y) {
      std::copy(image.ptr(y), image.ptr(y) + msg.step, msg.data.data() + static_cast<size_t>(y) * msg.step);
    }
  }
  sensor_msgs::msg::Image::SharedPtr toImageMsg() const
  { auto msg = std::make_shared<sensor_msgs::msg::Image>(); toImageMsg(*msg); return msg; }
  std_msgs::msg::Header header;
  std::string encoding;
  cv::Mat image;
};
using CvImagePtr = std::shared_ptr<CvImage>;
using CvImageConstPtr = std::shared_ptr<const CvImage>;
inline CvImagePtr toCvCopy(const sensor_msgs::msg::Image & msg, const std::string & encoding = std::string())
{
  const std::string wanted = encoding.empty() ? msg.encoding : encoding;
  if (static_cast<size_t>(msg.step) * msg.height != msg.data.size()) { throw Exception("Image is wrongly formed"); }
  if (getCvType(msg.encoding) != getCvType(wanted)) { throw Exception("conversion not in this stub"); }
  auto out = std::make_shared<CvImage>(
    msg.header, wanted, cv::Mat(msg.height, msg.width, getCvType(wanted)));
  for (uint32_t y = 0; y < msg.height; ++y) {
    const uint8_t * row = msg.data.data() + static_cast<size_t>(y) * msg.step;
    std::copy(row, row + out->image.step, out->image.ptr(y));
    for (uint32_t x = 0; wanted != msg.encoding && x < msg.width; ++x) {
      std::swap(out->image.ptr(y)[3 * x], out->image.ptr(y)[3 * x + 2]);
    }
  }
  return out;
}
inline CvImageConstPtr toCvShare(const sensor_msgs::msg::Image::ConstSharedPtr &, const std::string & = std::string())
{ return std::make_shared<CvImage>(); }
}
'''

_TYPE_ADAPTER = r'''#pragma once
#include <functional>
#include <rclcpp/rclcpp.hpp>
namespace rclcpp {
template<class CustomT, class RosT = void, class Enable = void> struct TypeAdapter {};
template<class CustomT, class RosT> struct Publisher<TypeAdapter<CustomT, RosT>> {
  using SharedPtr = std::shared_ptr<Publisher>;
  void publish(const CustomT & custom) { TypeAdapter<CustomT, RosT>::convert_to_ros_message(custom, last()); }
  static RosT & last() { static RosT message; return message; }
};
// Keeps the last callback, so that a test can hand it a message.
template<class CustomT, class RosT> struct Subscription<TypeAdapter<CustomT, RosT>> {
  using SharedPtr = std::shared_ptr<Subscription>;
  template<class CB> explicit Subscription(CB && callback) { last() = callback; }
  static std::function<void (const CustomT &)> & last()
  { static std::function<void (const CustomT &)> callback; return callback; }
};
}
'''

_IMAGE_TRANSPORT = r'''#pragma once
#include <functional>
#include <string>
#include <rclcpp/rclcpp.hpp>
#include <sensor_msgs/msg/image.hpp>
namespace image_transport {
struct Publisher { void publish(const sensor_msgs::msg::Image &) const {} };
struct Subscriber { using Callback = std::function<void (const sensor_msgs::msg::Image::ConstSharedPtr &)>; };
#if IT_POINTER
IT_POINTER_ATTR inline Publisher create_publisher(
  rclcpp::Node *, const std::string &, rmw_qos_profile_t = rmw_qos_profile_default) { return {}; }
IT_POINTER_ATTR inline Subscriber create_subscription(
  rclcpp::Node *, const std::string &, const Subscriber::Callback &, const std::string &,
  rmw_qos_profile_t = rmw_qos_profile_default) { return {}; }
#endif
#if IT_NODE_INTERFACES
using RequiredInterfaces = rclcpp::node_interfaces::NodeInterfaces<rclcpp::node_interfaces::NodeBaseInterface>;
inline Publisher create_publisher(RequiredInterfaces, const std::string &, rclcpp::QoS) { return {}; }
inline Subscriber create_subscription(
  RequiredInterfaces, const std::string &, const Subscriber::Callback &, const std::string &, rclcpp::QoS)
{ return {}; }
#endif
}  // namespace image_transport
'''

_DIAG_UPDATER = r'''#pragma once
#include <string>
#include <rclcpp/rclcpp.hpp>
namespace diagnostic_updater {
class Updater {
public:
  template<class NodeT> explicit Updater(NodeT, double = 1.0) {}
  void setHardwareID(const std::string &) {}
};
// update_functions.hpp 4.2.7
struct FrequencyStatusParam {
  FrequencyStatusParam(double * min_freq, double * max_freq, double tolerance = 0.1, int window_size = 5)
  : min_freq_(min_freq), max_freq_(max_freq), tolerance_(tolerance), window_size_(window_size) {}
  double * min_freq_; double * max_freq_; double tolerance_; int window_size_;
};
struct TimeStampStatusParam {
  TimeStampStatusParam(const double min_acceptable = -1, const double max_acceptable = 5)
  : max_acceptable_(max_acceptable), min_acceptable_(min_acceptable) {}
  double max_acceptable_; double min_acceptable_;
};
}  // namespace diagnostic_updater
'''

_DIAG_PUBLISHER = r'''#pragma once
#include <diagnostic_updater/diagnostic_updater.hpp>
namespace diagnostic_updater {
// publisher.hpp 4.2.7 L81-L200
class HeaderlessTopicDiagnostic {
public:
  HeaderlessTopicDiagnostic(std::string, Updater &, const FrequencyStatusParam &,
                            const rclcpp::Clock::SharedPtr & = std::make_shared<rclcpp::Clock>()) {}
  virtual ~HeaderlessTopicDiagnostic() = default;
  virtual void tick() {}
};
class TopicDiagnostic : public HeaderlessTopicDiagnostic {
public:
  TopicDiagnostic(std::string name, Updater & diag, const FrequencyStatusParam & freq,
                  const TimeStampStatusParam &,
                  const rclcpp::Clock::SharedPtr & clock = std::make_shared<rclcpp::Clock>())
  : HeaderlessTopicDiagnostic(name, diag, freq, clock) {}
  virtual void tick(const rclcpp::Time &) { HeaderlessTopicDiagnostic::tick(); }
};
}  // namespace diagnostic_updater
'''


def _write(root, rel, text):
    path = Path(root) / rel
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text, encoding='utf-8')


def build_ros_tree(distro, root):
    """Write the stub include tree for one distro and return its path."""
    facts = FIXTURE['cpp_headers']
    present = facts[distro]
    major = facts['rclcpp_version_major'][distro]
    qos = facts['message_filters_qos'][distro]
    ctor = facts['tf2_ros_ctor'][distro]
    _write(root, 'rclcpp/version.h', '#pragma once\n#define RCLCPP_VERSION_MAJOR %d\n' % major)
    _write(root, 'rclcpp/rclcpp.hpp', _RCLCPP)
    for rel, (ns, name, fields) in _MESSAGES.items():
        _write(root, rel, _MSG.format(ns=ns, name=name, fields=fields))
    mf = _MF_SUBSCRIBER.replace('MF_RMW_DEFAULT', '1' if qos == 'rmw' else '0')
    mf = mf.replace('MF_RMW_DEPRECATED', '1' if qos == 'both' else '0')
    mf = mf.replace('MF_QOS', '1' if qos in ('both', 'rclcpp') else '0')
    sync_form = facts['message_filters_time_synchronizer'][distro]
    sync = _MF_SYNC.replace('MF_TS_LEGACY_ATTR', '[[deprecated]]' if sync_form == 'both' else '')
    sync = sync.replace('MF_TS_LEGACY', '1' if sync_form in ('legacy', 'both') else '0')
    sync = sync.replace('MF_TS_QUEUE_ONLY', '1' if sync_form == 'legacy' else '0')
    sync = sync.replace('MF_TS_VARIADIC', '1' if sync_form in ('both', 'variadic') else '0')
    mf_headers = {
        'message_filters/subscriber': mf,
        'message_filters/synchronizer': sync,
        'message_filters/time_synchronizer': sync,
        'message_filters/sync_policies/approximate_time': sync,
    }
    for base, text in mf_headers.items():
        _write(root, base + '.hpp', text)
        if present['message_filters/subscriber.h']:
            _write(root, base + '.h', '#pragma once\n#include <%s.hpp>\n' % base)
    tf2 = {
        'tf2_ros/buffer': _TF2_BUFFER,
        'tf2_ros/transform_listener': _TF2_LISTENER,
        'tf2_ros/create_timer_ros': _TF2_TIMER,
        'tf2_ros/message_filter': _TF2_FILTER,
    }
    for base, text in tf2.items():
        text = text.replace('TF2_NODE_INTERFACES', '1' if ctor in ('both', 'node_interfaces') else '0')
        text = text.replace('TF2_PER_INTERFACE_ATTR', '[[deprecated]]' if ctor == 'both' else '')
        text = text.replace('TF2_PER_INTERFACE', '1' if ctor in ('both', 'interfaces') else '0')
        _write(root, base + '.hpp', text)
        if present['tf2_ros/buffer.h']:
            _write(root, base + '.h', '#pragma once\n#include <%s.hpp>\n' % base)
    _write(root, 'tf2_sensor_msgs/tf2_sensor_msgs.hpp', _TF2_SENSOR)
    _write(root, 'opencv2/opencv.hpp', _OPENCV)
    _write(root, 'rclcpp/type_adapter.hpp', _TYPE_ADAPTER)
    form = facts['image_transport_create'][distro]
    transport = _IMAGE_TRANSPORT.replace('IT_POINTER_ATTR', '[[deprecated]]' if form == 'both' else '')
    transport = transport.replace('IT_POINTER', '1' if form in ('pointer', 'both') else '0')
    transport = transport.replace('IT_NODE_INTERFACES', '1' if form in ('both', 'node_interfaces') else '0')
    _write(root, 'image_transport/image_transport.hpp', transport)
    if form != 'pointer':
        _write(root, 'image_transport/node_interfaces.hpp', '#pragma once\n')
    if present['cv_bridge/cv_bridge.hpp']:
        _write(root, 'cv_bridge/cv_bridge.hpp', _CV_BRIDGE)
    if present['cv_bridge/cv_bridge.h']:
        _write(root, 'cv_bridge/cv_bridge.h', _CV_BRIDGE)
    _write(root, 'diagnostic_updater/diagnostic_updater.hpp', _DIAG_UPDATER)
    _write(root, 'diagnostic_updater/publisher.hpp', _DIAG_PUBLISHER)
    return Path(root)


_MOVEIT_COMMON = r'''#pragma once
#include <cstdint>
#include <cstdio>
#include <memory>
#include <string>
#include <unordered_map>
#include <vector>
// Every call that can fail prints its name; call number stub::fail_at (from 1) fails.
namespace stub {
inline int fail_at = 0;
inline int count = 0;
inline int32_t error_code = 99999;     // what a failed plan(), move() or execute() returns
inline double failed_fraction = -1.0;  // what a failed computeCartesianPath() returns
inline bool call(const std::string & name) { std::puts(name.c_str()); return ++count != fail_at; }
}
namespace rclcpp { struct Node { using SharedPtr = std::shared_ptr<Node>; }; }
namespace geometry_msgs { namespace msg {
struct Point { double x{0}, y{0}, z{0}; };
struct Quaternion { double x{0}, y{0}, z{0}, w{1}; };
struct Pose { Point position; Quaternion orientation; };
} }
namespace shape_msgs { namespace msg {
struct SolidPrimitive { static constexpr uint8_t BOX = 1; uint8_t type{0}; std::vector<double> dimensions; };
} }
namespace moveit_msgs { namespace msg {
struct RobotTrajectory { std::string stub_path; };
// MoveItErrorCodes.msg: 1 is success; 0 and every other value is not.
struct MoveItErrorCodes { static constexpr int32_t SUCCESS = 1, FAILURE = 99999; int32_t val{0}; };
struct Constraints {};
struct CollisionObject {
  static constexpr int8_t ADD = 0;
  struct { std::string frame_id; } header;
  std::string id;
  std::vector<shape_msgs::msg::SolidPrimitive> primitives;
  std::vector<geometry_msgs::msg::Pose> primitive_poses;
  int8_t operation{0};
};
struct AttachedCollisionObject { std::string link_name; CollisionObject object; std::vector<std::string> touch_links; };
} }
namespace moveit { namespace core {
struct RobotModel {}; using RobotModelConstPtr = std::shared_ptr<const RobotModel>;
struct RobotState {}; using RobotStatePtr = std::shared_ptr<RobotState>;
// moveit_error_code.h 2.5.10, .hpp 2.12.4 and 2.15.3: true only for SUCCESS, and only when asked for a bool.
struct MoveItErrorCode : moveit_msgs::msg::MoveItErrorCodes {
  MoveItErrorCode(int code = 0) { val = code; }  // NOLINT: implicit, as upstream
  explicit operator bool() const { return val == SUCCESS; }
  bool operator==(const int c) const { return val == c; }
  bool operator!=(const int c) const { return val != c; }
};
} }
namespace robot_trajectory {
class RobotTrajectory {
public:
  RobotTrajectory(const moveit::core::RobotModelConstPtr &, const std::string &) {}
  RobotTrajectory & setRobotTrajectoryMsg(const moveit::core::RobotState &, const moveit_msgs::msg::RobotTrajectory &)
  { return *this; }
  void getRobotTrajectoryMsg(moveit_msgs::msg::RobotTrajectory &) const {}
};
}
'''

# MoveGroupInterface: 2.5.10 move_group_interface.h L743/L759; 2.12.4 move_group_interface.hpp L764-795.
# The target setters return bool; plan(), move() and execute() return MoveItErrorCode (2.5.10, 2.12.4, 2.15.3).
_MGI = r'''#pragma once
#include <moveit/common_stub.hpp>
namespace moveit { namespace planning_interface {
class MoveGroupInterface {
public:
  struct Plan {};
  MoveGroupInterface(const rclcpp::Node::SharedPtr &, const std::string & group) : name_(group) {}
  const std::string & getName() const { return name_; }
  moveit::core::RobotModelConstPtr getRobotModel() const { return nullptr; }
  moveit::core::RobotStatePtr getCurrentState(double = 1) const
  { return call("getCurrentState") ? std::make_shared<moveit::core::RobotState>() : nullptr; }
#if MOVEIT_DROP_JUMP
  [[deprecated("Drop jump_threshold")]] double computeCartesianPath(
    const std::vector<geometry_msgs::msg::Pose> & w, double s, double, moveit_msgs::msg::RobotTrajectory & t,
    bool a = true, moveit_msgs::msg::MoveItErrorCodes * e = nullptr) { return computeCartesianPath(w, s, t, a, e); }
  double computeCartesianPath(const std::vector<geometry_msgs::msg::Pose> & w, double,
    moveit_msgs::msg::RobotTrajectory & t, bool = true, moveit_msgs::msg::MoveItErrorCodes * = nullptr)
  { return path(w, t); }
#else
  double computeCartesianPath(const std::vector<geometry_msgs::msg::Pose> & w, double, double,
    moveit_msgs::msg::RobotTrajectory & t, bool = true, moveit_msgs::msg::MoveItErrorCodes * = nullptr)
  { return path(w, t); }
#endif
  void setPlanningTime(double) {}
  void setNumPlanningAttempts(unsigned int) {}
  void setMaxVelocityScalingFactor(double) {}
  void setMaxAccelerationScalingFactor(double) {}
  void setPlanningPipelineId(const std::string &) {}
  void setPlannerId(const std::string &) {}
  bool setNamedTarget(const std::string & name) { return call("setNamedTarget " + name); }
  bool setJointValueTarget(const std::vector<double> &) { return call("setJointValueTarget"); }
  bool setPoseTarget(const geometry_msgs::msg::Pose & pose) { return call("setPoseTarget " + height(pose)); }
  moveit::core::MoveItErrorCode plan(Plan &) { return code(call("plan")); }
  moveit::core::MoveItErrorCode move() { return code(call("move")); }
  moveit::core::MoveItErrorCode execute(const Plan &) { return code(call("execute plan")); }
  moveit::core::MoveItErrorCode execute(const moveit_msgs::msg::RobotTrajectory & t)
  { return code(call("execute " + t.stub_path)); }
private:
  bool call(const std::string & what) const { return stub::call(name_ + ": " + what); }
  static moveit::core::MoveItErrorCode code(bool ok)
  { return ok ? moveit::core::MoveItErrorCode::SUCCESS : stub::error_code; }
  static std::string height(const geometry_msgs::msg::Pose & pose)
  { char text[32]; std::snprintf(text, sizeof(text), "%.2f", pose.position.z); return text; }
  double path(const std::vector<geometry_msgs::msg::Pose> & w, moveit_msgs::msg::RobotTrajectory & t) const
  {
    const std::string name = height(w.front()) + "->" + height(w.back());
    const bool ok = call("path " + name);
    if (ok || stub::failed_fraction >= 0.0) { t.stub_path = name; }  // a partial path is returned too
    return ok ? 1.0 : stub::failed_fraction;
  }
  std::string name_;
};
} }
'''

# PlanningSceneInterface: applyCollisionObject and applyAttachedCollisionObject return the success field of the
# ApplyPlanningScene response, true also after a rejected attachment; getAttachedObjects returns the attached
# objects among the ids, none when its service call fails (planning_scene_interface.cpp 2.5.10, 2.12.4, 2.15.3).
_PSI = r'''#pragma once
#include <map>
#include <moveit/common_stub.hpp>
namespace moveit { namespace planning_interface {
class PlanningSceneInterface {
public:
  bool applyCollisionObject(const moveit_msgs::msg::CollisionObject & o) { return stub::call("scene: add " + o.id); }
  bool applyAttachedCollisionObject(const moveit_msgs::msg::AttachedCollisionObject & o)
  { return stub::call("scene: attach " + o.object.id); }
  std::map<std::string, moveit_msgs::msg::AttachedCollisionObject> getAttachedObjects(
    const std::vector<std::string> & ids = {})
  {
    std::map<std::string, moveit_msgs::msg::AttachedCollisionObject> found;
    if (stub::call("scene: is attached " + ids.at(0))) { found[ids[0]].object.id = ids[0]; }
    return found;
  }
};
} }
'''

# TimeOptimalTrajectoryGeneration: 2.5.10 .h L167-173, 2.12.4 .hpp L196-213 (no create()).
_TOTG = r'''#pragma once
#include <moveit/common_stub.hpp>
namespace trajectory_processing {
class TimeOptimalTrajectoryGeneration {
public:
  TimeOptimalTrajectoryGeneration(const double path_tolerance = 0.1, const double resample_dt = 0.1,
                                  const double min_angle_change = 0.001) {}
  bool computeTimeStamps(robot_trajectory::RobotTrajectory &, const double = 1.0, const double = 1.0) const
  { return stub::call("computeTimeStamps"); }
};
}
'''


def build_moveit_tree(version, root):
    """MoveIt 2.5.10 (Humble) or 2.12.4 (Jazzy) stub headers, .h and (Jazzy+) .hpp."""
    jazzy = version != '2.5.10'
    _write(root, 'moveit/common_stub.hpp', _MOVEIT_COMMON)
    mgi = _MGI.replace('MOVEIT_DROP_JUMP', '1' if jazzy else '0')
    names = {
        'moveit/move_group_interface/move_group_interface': mgi,
        'moveit/planning_scene_interface/planning_scene_interface': _PSI,
        'moveit/trajectory_processing/time_optimal_trajectory_generation': _TOTG,
        'moveit/robot_trajectory/robot_trajectory': '#pragma once\n#include <moveit/common_stub.hpp>\n',
    }
    for base, text in names.items():
        _write(root, base + '.h', text)
        if jazzy:
            _write(root, base + '.hpp', text)
    return Path(root)


_MOVEIT_CALL = re.compile(
    r'(?:\.|->)\s*(?:plan|move|execute|computeCartesianPath|getCurrentState|set\w*Target|apply\w+)\(')
# How to call the blocks that define a function; it must report failure to its caller.
_MOVEIT_FUNCTIONS = {'pick': 'pick(arm, gripper, grasp_confirmed) == PickResult::kSuccess',
                     'add_table': 'add_table(psi)'}


def moveit_blocks():
    """Name to block for each manipulation.md C++ block that calls MoveIt: the name of the function the
    block defines, else its line."""
    blocks = {}
    for block in fences('cpp', ['manipulation.md']):
        if _MOVEIT_CALL.search(strip_cpp(block.code)):
            defined = [name for name in _MOVEIT_FUNCTIONS if re.search(r'^[^\n=]*\b%s\(' % name, block.code, re.M)]
            name = defined[0] if defined and defined[0] not in blocks else 'line_%d' % block.line
            blocks[name] = block
    missing = sorted(set(_MOVEIT_FUNCTIONS) - set(blocks))
    if missing:
        raise LookupError('manipulation.md: no C++ block defines %s' % ', '.join(missing))
    return blocks


def moveit_unit(blocks, humble=False):
    """One C++ source with a function run_<name>() for each block. It calls next_step() after the block,
    which a block must not reach when one of its calls failed."""
    includes, functions = [], []
    for name, block in blocks.items():
        includes += [line for line in block.code.splitlines()
                     if line.startswith('#include') and '_interface/' not in line]
        code = '\n'.join('' if line.startswith('#include') else line for line in block.code.splitlines())
        if humble:  # the form the Cartesian block gives for Humble: jump_threshold before the trajectory
            code = re.sub(r'(computeCartesianPath\(\s*\w+,\s*[\w.]+,)', r'\1 0.0,', code)
        line = '#line %d "manipulation.md"\n' % block.line
        if name in _MOVEIT_FUNCTIONS:
            functions.append(line + code)
            code, line = 'if (!(%s)) { return; }' % _MOVEIT_FUNCTIONS[name], ''
        functions.append('void run_%s(RUN_PARAMETERS)\n{\n{\n%s%s\n}\nnext_step();\n}' % (name, line, code))
    return _MOVEIT_UNIT % ('\n'.join(includes), '\n'.join(functions))


_MOVEIT_UNIT = r'''#include <functional>
#include <memory>
#include <vector>
#if __has_include(<moveit/move_group_interface/move_group_interface.hpp>)
#include <moveit/move_group_interface/move_group_interface.hpp>
#include <moveit/planning_scene_interface/planning_scene_interface.hpp>
#else
#include <moveit/move_group_interface/move_group_interface.h>
#include <moveit/planning_scene_interface/planning_scene_interface.h>
#endif
%s
extern geometry_msgs::msg::Pose object_pose;
extern moveit::planning_interface::PlanningSceneInterface psi;
extern moveit_msgs::msg::AttachedCollisionObject attached_object;
void next_step();
#define RUN_PARAMETERS \
  rclcpp::Node::SharedPtr node, moveit::planning_interface::MoveGroupInterface & arm, \
  moveit::planning_interface::MoveGroupInterface & gripper, const std::function<bool()> & grasp_confirmed, \
  moveit::planning_interface::MoveGroupInterface & move_group, const geometry_msgs::msg::Pose & current_pose, \
  const geometry_msgs::msg::Pose & target_pose, moveit_msgs::msg::RobotTrajectory & trajectory, \
  double path_tolerance, double max_velocity_scaling, double max_acceleration_scaling
%s
'''


# micro-ROS C stubs. The rclc executor model follows executor.c at 4.0.2/6.1.2
# (L1765 prepare, L1802 spin_some) and 6.2.3/6.3.0 (L1771, L1808): prepare and
# spin_some initialise the wait set when it is not valid; add_* finalises a valid
# one (L240-241, L289-290, L333-334).
_UROS_HEADER = r'''#pragma once
#include <stdbool.h>
#include <stdint.h>
#include <stdio.h>
#include <stddef.h>
typedef int rcl_ret_t;
typedef int rmw_ret_t;
#define RCL_RET_OK 0
#define RMW_RET_OK 0
#define RCL_MS_TO_NS(ms) ((int64_t)(ms) * 1000000LL)
#define ROSIDL_GET_MSG_TYPE_SUPPORT(a, b, c) ((const void *)0)
#define ON_NEW_DATA 0
#define pdMS_TO_TICKS(ms) (ms)
typedef struct { int unused; } rcl_allocator_t;
typedef struct { int unused; } rcl_node_t;
typedef struct { int unused; } rcl_publisher_t;
typedef struct { int unused; } rcl_subscription_t;
typedef struct rcl_timer_s rcl_timer_t;
typedef void (*rcl_timer_callback_t)(rcl_timer_t *, int64_t);
struct rcl_timer_s { rcl_timer_callback_t cb; };
typedef struct { int unused; } rcl_context_t;
typedef struct { rcl_context_t context; } rclc_support_t;
typedef struct { size_t capacity; size_t used; bool wait_set_valid; rcl_timer_t * timer; } rclc_executor_t;
typedef struct { int32_t sec; uint32_t nanosec; } stub_time_t;
typedef struct { struct { stub_time_t stamp; } header; } sensor_msgs__msg__Imu;
typedef struct { struct { double x, y, z; } linear, angular; } geometry_msgs__msg__Twist;
rcl_allocator_t rcl_get_default_allocator(void);
rcl_ret_t rclc_support_init(rclc_support_t *, int, const char * const *, rcl_allocator_t *);
rcl_ret_t rclc_node_init_default(rcl_node_t *, const char *, const char *, rclc_support_t *);
rcl_ret_t rclc_publisher_init_best_effort(rcl_publisher_t *, rcl_node_t *, const void *, const char *);
rcl_ret_t rclc_subscription_init_default(rcl_subscription_t *, rcl_node_t *, const void *, const char *);
rcl_ret_t rclc_timer_init_default(rcl_timer_t *, rclc_support_t *, int64_t, rcl_timer_callback_t);
rcl_ret_t rclc_executor_init(rclc_executor_t *, rcl_context_t *, size_t, rcl_allocator_t *);
rcl_ret_t rclc_executor_add_timer(rclc_executor_t *, rcl_timer_t *);
rcl_ret_t rclc_executor_prepare(rclc_executor_t *);
rcl_ret_t rclc_executor_spin_some(rclc_executor_t *, int64_t);
rcl_ret_t rcl_publish(const rcl_publisher_t *, const void *, void *);
bool rmw_uros_epoch_synchronized(void);
int64_t rmw_uros_epoch_nanos(void);
rmw_ret_t rmw_uros_sync_session(const int);
int64_t esp_timer_get_time(void);
void vTaskDelay(uint32_t);
int xTaskCreate(void (*)(void *), const char *, uint32_t, void *, int, void *);
void read_imu_sensor(sensor_msgs__msg__Imu *);
void set_motor_speeds(double, double);
'''


def build_uros_tree(root):
    """One header reachable under every include name the micro-ROS blocks use."""
    _write(root, 'uros_stub.h', _UROS_HEADER)
    for rel in ('freertos/FreeRTOS.h', 'freertos/task.h', 'esp_timer.h', 'rcl/rcl.h', 'rcl/error_handling.h',
                'rclc/rclc.h', 'rclc/executor.h', 'rmw_microros/rmw_microros.h', 'sensor_msgs/msg/imu.h',
                'geometry_msgs/msg/twist.h'):
        _write(root, rel, '#pragma once\n#include <uros_stub.h>\n')
    return Path(root)
