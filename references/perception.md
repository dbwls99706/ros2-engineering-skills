# Perception Pipelines

## Table of contents

1. image_transport
2. cv_bridge for OpenCV integration
3. Point cloud processing with PCL
4. Depth camera pipelines
5. Camera calibration
6. AprilTag / ArUco detection
7. Sensor fusion
8. ML model integration in ROS 2
9. Common failures and fixes

---

## 1. image_transport

`image_transport` provides transport selection and optional compression for image
messages. Prefer it for conventional ROS image-topic pipelines when you want
transport plugins such as compressed images. Raw `sensor_msgs/Image` or an
existing transport can still be the right choice when another protocol owns the
wire format, exact original bytes/metadata must be preserved, or measured
latency/copy constraints require a different path.

### Publisher (C++)

```cpp
#include <image_transport/image_transport.hpp>
#if __has_include(<cv_bridge/cv_bridge.hpp>)
#include <cv_bridge/cv_bridge.hpp>
#else
#include <cv_bridge/cv_bridge.h>  // Humble (cv_bridge 3.2) has only the .h header
#endif
#include <opencv2/opencv.hpp>
#include <rclcpp/rclcpp.hpp>
#include <sensor_msgs/msg/camera_info.hpp>

class CameraDriver : public rclcpp::Node
{
public:
  CameraDriver() : Node("camera_driver")
  {
    // image_transport publisher. It always advertises camera/image (raw), and one more
    // topic for each transport plugin that is installed on this side, for example:
    //   camera/image/compressed (JPEG), from compressed_image_transport
    //   camera/image/compressedDepth (depth images), from compressed_depth_image_transport
    //   camera/image/theora (video stream), from theora_image_transport
#if __has_include(<image_transport/node_interfaces.hpp>)  // Lyrical and later
    it_pub_ = image_transport::create_publisher(*this, "camera/image", rclcpp::QoS(10));
#else  // Humble, Jazzy, Kilted
    it_pub_ = image_transport::create_publisher(this, "camera/image", rmw_qos_profile_default);
#endif

    // Also publish CameraInfo (required for 3D perception)
    info_pub_ = create_publisher<sensor_msgs::msg::CameraInfo>(
      "camera/camera_info", rclcpp::SensorDataQoS());

    timer_ = create_wall_timer(
      std::chrono::milliseconds(33),  // ~30 Hz
      std::bind(&CameraDriver::capture, this));
  }

private:
  void capture()
  {
    wait_for_frame();  // returns when a frame has arrived (OpenCV: VideoCapture::grab())

    // The stamp is the time the image was taken. Prefer the time the device or its
    // driver gives, once its offset to the ROS clock is known. Without one, stamp here:
    // after the frame arrived, before it is decoded or converted, minus a known delay.
    // (A driver that queues frames can still hand over an older one.)
    auto header = std_msgs::msg::Header();
    header.stamp = get_clock()->now();
    header.frame_id = "camera_optical_frame";

    cv::Mat frame = decode_frame();  // OpenCV: VideoCapture::retrieve()

    auto msg = cv_bridge::CvImage(header, "bgr8", frame).toImageMsg();
    it_pub_.publish(*msg);

    auto info_msg = build_camera_info(header);
    info_pub_->publish(info_msg);
  }

  image_transport::Publisher it_pub_;
  rclcpp::Publisher<sensor_msgs::msg::CameraInfo>::SharedPtr info_pub_;
  rclcpp::TimerBase::SharedPtr timer_;
};
```

### Subscriber (C++)

```cpp
#include <image_transport/image_transport.hpp>
#if __has_include(<cv_bridge/cv_bridge.hpp>)
#include <cv_bridge/cv_bridge.hpp>
#else
#include <cv_bridge/cv_bridge.h>  // Humble (cv_bridge 3.2) has only the .h header
#endif
#include <rclcpp/rclcpp.hpp>

class ImageProcessor : public rclcpp::Node
{
public:
  ImageProcessor() : Node("image_processor")
  {
    // Subscribes only to camera/image/compressed: there is no fallback to another
    // transport. Without compressed_image_transport installed here, this call throws
    // image_transport::TransportLoadException.
    auto callback = std::bind(&ImageProcessor::image_callback, this, std::placeholders::_1);
#if __has_include(<image_transport/node_interfaces.hpp>)  // Lyrical and later
    it_sub_ = image_transport::create_subscription(
      *this, "camera/image", callback, "compressed", rclcpp::SensorDataQoS());
#else  // Humble, Jazzy, Kilted
    it_sub_ = image_transport::create_subscription(
      this, "camera/image", callback, "compressed", rmw_qos_profile_sensor_data);
#endif
  }

private:
  void image_callback(const sensor_msgs::msg::Image::ConstSharedPtr & msg)
  {
    cv::Mat image = cv_bridge::toCvShare(msg, "bgr8")->image;
    // Process with OpenCV...
  }

  image_transport::Subscriber it_sub_;
};
```

`compressed` needs `ros-${ROS_DISTRO}-compressed-image-transport` on both sides. A
plain desktop installation has only `raw`: the subscriber above then stops with the
exception, and if only the publisher's side lacks the plugin, no image arrives. Use
`"raw"` when the plugin may be missing; `image_transport::getLoadableTransports()`
lists what is installed.

### Compression parameters

```bash
# The parameters live on the publishing node and use "." separators, built from
# the topic name relative to the node's namespace. List them first: in a
# namespaced node the generated name can differ from the examples below.
ros2 param list /camera_driver | grep -E 'jpeg_quality|png_level'

# Humble (compressed_image_transport 2.5): <topic>.<parameter>
ros2 param set /camera_driver camera.image.jpeg_quality 50

# Jazzy and later: <topic>.compressed.<parameter>
# (Jazzy and Kilted also keep the Humble-style name as a deprecated alias)
ros2 param set /camera_driver camera.image.compressed.jpeg_quality 50
ros2 param set /camera_driver camera.image.compressed.png_level 3
```

## 2. cv_bridge for OpenCV integration

### ROS message ↔ OpenCV conversion

```cpp
#if __has_include(<cv_bridge/cv_bridge.hpp>)
#include <cv_bridge/cv_bridge.hpp>
#else
#include <cv_bridge/cv_bridge.h>  // Humble (cv_bridge 3.2) has only the .h header
#endif

// ROS Image → OpenCV Mat (zero-copy if possible)
void callback(const sensor_msgs::msg::Image::ConstSharedPtr & msg)
{
  // toCvShare: zero-copy (returns const reference, read-only)
  auto cv_ptr = cv_bridge::toCvShare(msg, "bgr8");
  const cv::Mat & image = cv_ptr->image;

  // toCvCopy: deep copy (when you need to modify the image)
  auto cv_copy = cv_bridge::toCvCopy(msg, "bgr8");
  cv::GaussianBlur(cv_copy->image, cv_copy->image, cv::Size(5, 5), 0);

  // Publish modified image
  pub_->publish(*cv_copy->toImageMsg());
}

// OpenCV Mat → ROS Image
cv::Mat processed;
auto out_msg = cv_bridge::CvImage(header, "bgr8", processed).toImageMsg();
```

### Encoding reference

| ROS encoding | OpenCV type | Channels | Use case |
|---|---|---|---|
| `bgr8` | `CV_8UC3` | 3 | Standard color image |
| `rgb8` | `CV_8UC3` | 3 | RGB color (some cameras) |
| `mono8` | `CV_8UC1` | 1 | Grayscale |
| `mono16` | `CV_16UC1` | 1 | Depth image (mm) |
| `32FC1` | `CV_32FC1` | 1 | Depth image (meters) |
| `bgra8` | `CV_8UC4` | 4 | Color with alpha |

### Python cv_bridge

```python
from cv_bridge import CvBridge
import cv2

bridge = CvBridge()

def image_callback(msg):
    # ROS → OpenCV
    cv_image = bridge.imgmsg_to_cv2(msg, desired_encoding='bgr8')

    # Process
    gray = cv2.cvtColor(cv_image, cv2.COLOR_BGR2GRAY)
    edges = cv2.Canny(gray, 50, 150)

    # OpenCV → ROS
    out_msg = bridge.cv2_to_imgmsg(edges, encoding='mono8')
    out_msg.header = msg.header
    publisher.publish(out_msg)
```

### Type adapters for perception (copy avoidance)

A type adapter (Humble+) can let application code publish a custom type such as
`cv::Mat` and can avoid some serialization or conversion work on supported
intra-process paths. It is not automatically zero-copy end to end: adapter
conversion functions may still allocate or copy, and inter-process DDS paths
normally serialize data.

```cpp
#include <stdexcept>

#include <rclcpp/rclcpp.hpp>
#include <rclcpp/type_adapter.hpp>
#include <sensor_msgs/msg/image.hpp>
#if __has_include(<cv_bridge/cv_bridge.hpp>)
#include <cv_bridge/cv_bridge.hpp>
#else
#include <cv_bridge/cv_bridge.h>  // Humble (cv_bridge 3.2) has only the .h header
#endif

// CvImage keeps the stamp, the frame and the encoding beside the pixels; a bare
// cv::Mat has none of them, so its adapter could only make them up.
template<>
struct rclcpp::TypeAdapter<cv_bridge::CvImage, sensor_msgs::msg::Image>
{
  using is_specialized = std::true_type;
  using custom_type = cv_bridge::CvImage;
  using ros_message_type = sensor_msgs::msg::Image;

  static void convert_to_ros_message(const custom_type & source, ros_message_type & destination)
  {
    if (source.image.type() != cv_bridge::getCvType(source.encoding)) {
      throw std::invalid_argument("cv::Mat type does not match encoding " + source.encoding);
    }
    source.toImageMsg(destination);  // also packs the rows of a crop or a padded cv::Mat
  }
  static void convert_to_custom(const ros_message_type & source, custom_type & destination)
  {
    // Checks step and data size, and converts rgb8 and other color encodings
    destination = *cv_bridge::toCvCopy(source, "bgr8");
  }
};

// Define a convenient alias for the adapted type
using AdaptedImage = rclcpp::TypeAdapter<cv_bridge::CvImage, sensor_msgs::msg::Image>;

// Publish with the header of the image that my_cv_mat was made from.
void publish_result(
  rclcpp::Publisher<AdaptedImage> & publisher,  // node->create_publisher<AdaptedImage>("image", 10)
  const std_msgs::msg::Header & header, const cv::Mat & my_cv_mat)
{
  publisher.publish(cv_bridge::CvImage(header, "bgr8", my_cv_mat));
}
```

The example's `convert_to_custom()` deliberately calls `toCvCopy()`, so that
conversion path still deep-copies the image. Treat copy avoidance as a property
of the actual publisher/subscriber/RMW path and measure it instead of assuming
that all copies are removed. A copy of a `CvImage` or `cv::Mat` shares its pixels:
with intra-process communication, do not write into them after `publish()`.

`convert_to_custom()` runs before your callback. An image that cannot become `bgr8`
(a `16UC1` depth image, a wrong `step`) throws `cv_bridge::Exception` there, which no
`try` in the callback catches, so it leaves `spin()`. Where such images can arrive,
subscribe to `sensor_msgs::msg::Image` and call `toCvCopy()` inside `try`/`catch`.

## 3. Point cloud processing with PCL

### Subscribing to point clouds

```cpp
#include <sensor_msgs/msg/point_cloud2.hpp>
#include <pcl_conversions/pcl_conversions.h>
#include <pcl/point_types.h>
#include <pcl/filters/voxel_grid.h>
#include <pcl/filters/passthrough.h>
#include <pcl/segmentation/sac_segmentation.h>

class PointCloudProcessor : public rclcpp::Node
{
public:
  PointCloudProcessor() : Node("pcl_processor")
  {
    sub_ = create_subscription<sensor_msgs::msg::PointCloud2>(
      "points", rclcpp::SensorDataQoS(),
      std::bind(&PointCloudProcessor::cloud_callback, this, std::placeholders::_1));

    pub_ = create_publisher<sensor_msgs::msg::PointCloud2>(
      "filtered_points", rclcpp::SensorDataQoS());
  }

private:
  void cloud_callback(const sensor_msgs::msg::PointCloud2::ConstSharedPtr msg)
  {
    // ROS → PCL
    pcl::PointCloud<pcl::PointXYZ>::Ptr cloud(new pcl::PointCloud<pcl::PointXYZ>);
    pcl::fromROSMsg(*msg, *cloud);

    // Voxel grid downsampling (reduce point count)
    pcl::VoxelGrid<pcl::PointXYZ> voxel;
    voxel.setInputCloud(cloud);
    voxel.setLeafSize(0.01f, 0.01f, 0.01f);  // 1cm resolution
    pcl::PointCloud<pcl::PointXYZ>::Ptr filtered(new pcl::PointCloud<pcl::PointXYZ>);
    voxel.filter(*filtered);

    // Passthrough filter (crop to region of interest)
    pcl::PassThrough<pcl::PointXYZ> pass;
    pass.setInputCloud(filtered);
    pass.setFilterFieldName("z");
    pass.setFilterLimits(0.1, 2.0);  // Keep points 0.1m to 2.0m
    pcl::PointCloud<pcl::PointXYZ>::Ptr cropped(new pcl::PointCloud<pcl::PointXYZ>);
    pass.filter(*cropped);

    // PCL → ROS
    sensor_msgs::msg::PointCloud2 output;
    pcl::toROSMsg(*cropped, output);
    output.header = msg->header;
    pub_->publish(output);
  }

  rclcpp::Subscription<sensor_msgs::msg::PointCloud2>::SharedPtr sub_;
  rclcpp::Publisher<sensor_msgs::msg::PointCloud2>::SharedPtr pub_;
};
```

### Plane segmentation (RANSAC)

```cpp
// Find the dominant plane (e.g., table surface)
pcl::SACSegmentation<pcl::PointXYZ> seg;
seg.setOptimizeCoefficients(true);
seg.setModelType(pcl::SACMODEL_PLANE);
seg.setMethodType(pcl::SAC_RANSAC);
seg.setDistanceThreshold(0.01);  // 1cm inlier threshold
seg.setInputCloud(cloud);

pcl::ModelCoefficients::Ptr coefficients(new pcl::ModelCoefficients);
pcl::PointIndices::Ptr inliers(new pcl::PointIndices);
seg.segment(*inliers, *coefficients);

// Extract non-plane points (objects on the table)
pcl::ExtractIndices<pcl::PointXYZ> extract;
extract.setInputCloud(cloud);
extract.setIndices(inliers);
extract.setNegative(true);  // Keep points NOT on the plane
pcl::PointCloud<pcl::PointXYZ>::Ptr objects(new pcl::PointCloud<pcl::PointXYZ>);
extract.filter(*objects);
```

## 4. Depth camera pipelines

### RealSense D435/D455 setup

```bash
# Install RealSense ROS 2 wrapper
sudo apt install ros-${ROS_DISTRO}-realsense2-camera

# The arguments of the installed version
ros2 launch realsense2_camera rs_launch.py --show-args

# Launch with aligned depth
ros2 launch realsense2_camera rs_launch.py \
  align_depth.enable:=true \
  depth_module.depth_profile:=640x480x30 \
  rgb_camera.color_profile:=640x480x30
```

These names are for realsense2_camera 4.55.1 and later (4.59.2 is released for every
distribution here). `camera_namespace` and `camera_name` both default to `camera`, so
the topics start with `/camera/camera/`. Versions up to 4.54.1 have
`depth_module.profile` and `rgb_camera.profile`, no `camera_namespace`, and topics that
start with `/camera/`. An argument the launch file does not know stops nothing,
at most with a warning, and a size the camera does not support falls back to its default: check `width` and
`height` in the published CameraInfo.

### Depth to point cloud pipeline

Depth and color come from two cameras in the housing, each with its own position and
intrinsics. Equal stamps say that two images belong to the same moment, not that pixel
(u, v) shows the same point in both. Color a cloud in one of two ways:

1. **The driver does it.** Start it with `pointcloud.enable:=true` and read
   `/camera/camera/depth/color/points`. The driver uses its own calibration; neither
   `align_depth.enable` nor `depth_image_proc` is needed.
2. **`depth_image_proc` does it**, from depth that is registered to the color camera.
   With `align_depth.enable:=true` the driver adds
   `/camera/camera/aligned_depth_to_color/image_raw`; `depth/image_rect_raw` stays
   unaligned.

```python
# Launch file, inside the composable_node_descriptions of a ComposableNodeContainer
ComposableNode(
    package='depth_image_proc',
    plugin='depth_image_proc::PointCloudXyzrgbNode',
    name='point_cloud_xyzrgb',
    remappings=[
        ('depth_registered/image_rect', '/camera/camera/aligned_depth_to_color/image_raw'),
        ('rgb/image_rect_color', '/camera/camera/color/image_raw'),
        # Humble reads this name; Jazzy and later take the camera_info beside the color image
        ('rgb/camera_info', '/camera/camera/color/camera_info'),
        ('points', '/camera/camera/depth_registered/points'),
    ])
```

Raw depth in place of the aligned topic gives a cloud that looks right, with colors on
the wrong points and with wrong coordinates. When both images have the same size, the
only sign is a warning about different frame ids. Also check:

- Both images have the same size and the frame `camera_color_optical_frame`.
- The node uses `P` of the color CameraInfo and ignores the distortion `D`. If `D` is
  not zero, rectify the color image and the aligned depth with `image_proc` first, the
  depth with `interpolation: 0` (nearest), so that depths are not mixed at edges.
- On Humble, Jazzy and Kilted it subscribes to the images as reliable. A driver set to
  `depth_qos:=SENSOR_DATA` or `color_qos:=SENSOR_DATA` (best effort) does not connect to
  it over DDS. Lyrical and Rolling use the system default of the RMW, which is best
  effort with Fast DDS and reliable with Cyclone DDS: check with
  `ros2 topic info -v <topic>`.
- From Jazzy on it subscribes to its inputs only while something subscribes to `points`.
- For a camera without an aligned topic, `depth_image_proc::RegisterNode` registers the
  depth. It needs TF between the two optical frames.

### Depth image processing

```cpp
void depth_callback(const sensor_msgs::msg::Image::ConstSharedPtr & depth_msg)
{
  auto cv_depth = cv_bridge::toCvShare(depth_msg, "16UC1");  // Depth in mm
  const cv::Mat & depth = cv_depth->image;

  // Get distance at pixel (320, 240) — center of VGA image
  uint16_t depth_mm = depth.at<uint16_t>(240, 320);
  double distance_m = depth_mm * 0.001;  // Convert mm to meters

  // Create obstacle mask: anything closer than 1m
  cv::Mat obstacle_mask;
  cv::inRange(depth, 1, 1000, obstacle_mask);  // 1mm to 1000mm = 0.001m to 1m
}
```

## 5. Camera calibration

### Intrinsic calibration

```bash
# Use ROS 2 camera_calibration package
ros2 run camera_calibration cameracalibrator \
  --size 8x6 \
  --square 0.025 \
  image:=/camera/image_raw \
  camera:=/camera
```

### Extrinsic calibration (camera-to-robot)

Use `hand_eye_calibration` or manual measurement:

```xml
<!-- In URDF — camera mount relative to base -->
<joint name="camera_joint" type="fixed">
  <parent link="base_link"/>
  <child link="camera_link"/>
  <origin xyz="0.3 0.0 0.5" rpy="0 0.3 0"/>
</joint>

<!-- Optical frame rotation (required!) -->
<joint name="camera_optical_joint" type="fixed">
  <parent link="camera_link"/>
  <child link="camera_optical_frame"/>
  <origin xyz="0 0 0" rpy="${-pi/2} 0 ${-pi/2}"/>
</joint>
```

**Optical frame convention:** ROS uses X-right, Y-down, Z-forward for camera
optical frames. This differs from the robot convention (X-forward, Y-left,
Z-up). The rotation above converts between them.

## 6. AprilTag / ArUco detection

### AprilTag detection

```bash
# Install
sudo apt install ros-jazzy-apriltag-ros

# Launch detector. It expects a rectified image (e.g. from image_proc) plus the
# matching CameraInfo with the same stamp; the raw image is not rectified.
ros2 run apriltag_ros apriltag_node --ros-args \
  -r image_rect:=/camera/image_rect \
  -r camera_info:=/camera/camera_info \
  -p family:=36h11 \
  -p size:=0.05  # Tag size in meters
```

QoS: the detector's *input* image subscription uses the `qos_profile` parameter
(default `default`, i.e. reliable) in apriltag_ros 3.4 (Humble, Jazzy, Lyrical,
Rolling) and the fixed sensor-data profile (best effort) in 3.2 (Kilted); match the
camera publisher. The `detections` *output* is published with `QoS(1)` (reliable,
keep last 1) in both.

### Using detected tags for localization

`AprilTagDetection` has no pose field (its fields: family, id, hamming, goodness,
decision_margin, centre, corners, homography). The pose goes to TF, with the image's
stamp and a child frame named by the `tag.frames` parameter or, by default,
`<family>:<id>` (for example `tag36h11:0`). In apriltag_ros 3.3 and later (Humble,
Jazzy, Lyrical, Rolling) a transform is sent only when pose estimation is on
(`pose_estimation_method` names a known method) and the camera is calibrated (the
CameraInfo has a size and non-zero `P` intrinsics). 3.2 (Kilted) sends one for every
detection it publishes: pose estimation cannot be turned off there, and the pose is
computed from the CameraInfo `P` matrix even when that matrix is unset, so check the
calibration before using the pose.
The detector publishes `detections` first and sends the transforms afterwards, so a
lookup inside the detections callback races the TF message. Record the detection and
resolve it from a timer instead:

```python
from collections import deque

from apriltag_msgs.msg import AprilTagDetectionArray
from rclpy.duration import Duration
from rclpy.node import Node
from rclpy.time import Time
from tf2_ros import Buffer, TransformException, TransformListener

TAG_FRAMES = {}  # mirror the detector's tag.ids -> tag.frames, e.g. {0: 'dock'}
MAX_PENDING = 50  # bounded queue: the oldest detection is dropped beyond this
MAX_AGE = Duration(seconds=1.0)  # give up on a detection whose TF never arrives


def tag_frame(family, tag_id):
    # A configured tag.frames name wins over the default "<family>:<id>"
    return TAG_FRAMES.get(tag_id, f'{family}:{tag_id}')


class TagLocalizer(Node):
    def __init__(self):
        super().__init__('tag_localizer')
        self.buffer = Buffer()
        self.listener = TransformListener(self.buffer, self)
        self.pending = deque(maxlen=MAX_PENDING)  # (child frame, stamp)
        self.create_subscription(AprilTagDetectionArray, 'detections', self.on_detections, 10)
        self.create_timer(0.05, self.resolve_pending)

    def on_detections(self, msg):
        stamp = Time.from_msg(msg.header.stamp)
        if stamp.nanoseconds == 0:
            # TF reads time 0 as "latest": refuse instead of pairing the detection
            # with a transform from another time
            self.get_logger().warn('detections without a stamp ignored')
            return
        for det in msg.detections:
            self.pending.append((tag_frame(det.family, det.id), stamp))

    def resolve_pending(self):
        now = self.get_clock().now()
        waiting = deque(maxlen=MAX_PENDING)
        for child, stamp in self.pending:
            if now - stamp > MAX_AGE:
                self.get_logger().warn(f'no transform map -> {child} for this stamp; dropped')
                continue
            # No timeout here: the timer retries, and blocking would stall the executor
            if not self.buffer.can_transform('map', child, stamp):
                waiting.append((child, stamp))
                continue
            try:
                tf = self.buffer.lookup_transform('map', child, stamp)
            except TransformException as exc:  # the buffer can change between the calls
                self.get_logger().warn(f'{child}: {exc}')
                continue
            self.on_tag_pose(child, tf)
        self.pending = waiting

    def on_tag_pose(self, child, tf):
        pass  # tf.transform: the tag pose in 'map' at the detection's stamp
```

## 7. Sensor fusion

### Time synchronization for multi-sensor

```cpp
#include <functional>
#include <memory>

#include <message_filters/subscriber.hpp>
#include <message_filters/sync_policies/approximate_time.hpp>
#include <message_filters/synchronizer.hpp>
#include <rclcpp/rclcpp.hpp>
#include <rclcpp/version.h>
#include <sensor_msgs/msg/image.hpp>
#if __has_include(<cv_bridge/cv_bridge.hpp>)
#include <cv_bridge/cv_bridge.hpp>
#else
#include <cv_bridge/cv_bridge.h>  // Humble (cv_bridge 3.2) has only the .h header
#endif

using SyncPolicy = message_filters::sync_policies::ApproximateTime<
  sensor_msgs::msg::Image,
  sensor_msgs::msg::Image>;

class RGBDProcessor : public rclcpp::Node
{
public:
  RGBDProcessor() : Node("rgbd_processor")
  {
    // Sensor-data QoS (best effort) also matches best-effort camera publishers;
    // the Humble/Jazzy default is reliable. message_filters takes rmw_qos_profile_t
    // on Humble/Jazzy and rclcpp::QoS from Kilted (required on Lyrical/Rolling).
#if RCLCPP_VERSION_MAJOR >= 29
    const rclcpp::QoS qos = rclcpp::SensorDataQoS();
#else
    const rmw_qos_profile_t qos = rmw_qos_profile_sensor_data;
#endif
    // Default RealSense topics (Section 4). The synchronizer pairs by time only: for
    // pixels that match, take the depth image that is aligned to the color camera.
    rgb_sub_.subscribe(this, "camera/camera/color/image_raw", qos);
    depth_sub_.subscribe(this, "camera/camera/aligned_depth_to_color/image_raw", qos);

    sync_ = std::make_shared<message_filters::Synchronizer<SyncPolicy>>(
      SyncPolicy(10), rgb_sub_, depth_sub_);
    sync_->registerCallback(
      std::bind(&RGBDProcessor::synced_callback, this,
                std::placeholders::_1, std::placeholders::_2));
  }

private:
  void synced_callback(
    const sensor_msgs::msg::Image::ConstSharedPtr & rgb,
    const sensor_msgs::msg::Image::ConstSharedPtr & depth)
  {
    // Both images are close in time; they share pixels only because the depth is aligned
    auto cv_rgb = cv_bridge::toCvShare(rgb, "bgr8")->image;
    auto cv_depth = cv_bridge::toCvShare(depth, "16UC1")->image;
    // Process synchronized RGB-D pair...
  }

  message_filters::Subscriber<sensor_msgs::msg::Image> rgb_sub_;
  message_filters::Subscriber<sensor_msgs::msg::Image> depth_sub_;
  std::shared_ptr<message_filters::Synchronizer<SyncPolicy>> sync_;
};
```

### robot_localization (EKF sensor fusion)

```yaml
# ekf.yaml — fuse wheel odometry + IMU
ekf_filter_node:
  ros__parameters:
    frequency: 50.0
    sensor_timeout: 0.1
    two_d_mode: true
    publish_tf: true

    map_frame: map
    odom_frame: odom
    base_link_frame: base_link
    world_frame: odom

    odom0: /wheel_odom
    odom0_config: [true, true, false,     # x, y, z
                   false, false, true,     # roll, pitch, yaw
                   false, false, false,    # vx, vy, vz
                   false, false, true,     # vroll, vpitch, vyaw
                   false, false, false]    # ax, ay, az

    imu0: /imu/data
    imu0_config: [false, false, false,
                  false, false, true,      # yaw from IMU
                  false, false, false,
                  false, false, true,      # vyaw from IMU
                  true, false, false]      # ax from IMU
```

## 8. ML model integration in ROS 2

### YOLO detection node pattern

```python
import rclpy
from rclpy.node import Node
from rclpy.qos import qos_profile_sensor_data
from sensor_msgs.msg import Image
from vision_msgs.msg import Detection2DArray, Detection2D, ObjectHypothesisWithPose
from cv_bridge import CvBridge
from ultralytics import YOLO

class YOLODetector(Node):
    def __init__(self):
        super().__init__('yolo_detector')
        self.declare_parameter('model_path', 'yolov8n.pt')
        self.declare_parameter('confidence_threshold', 0.5)

        model_path = self.get_parameter('model_path').value
        self.conf_threshold = self.get_parameter('confidence_threshold').value

        self.model = YOLO(model_path)
        self.bridge = CvBridge()

        # Best effort connects to best-effort and to reliable cameras. Over DDS a reliable
        # subscription (a plain depth such as 10) gets nothing from a best-effort camera;
        # rmw_zenoh_cpp connects both.
        self.sub = self.create_subscription(
            Image, 'camera/image_raw', self.detect, qos_profile_sensor_data)
        self.pub = self.create_publisher(
            Detection2DArray, 'detections', 10)
        self.debug_pub = self.create_publisher(
            Image, 'detection_image', 10)

    def detect(self, msg: Image):
        frame = self.bridge.imgmsg_to_cv2(msg, 'bgr8')
        results = self.model(frame, conf=self.conf_threshold, verbose=False)

        det_array = Detection2DArray()
        det_array.header = msg.header

        for result in results:
            for box in result.boxes:
                det = Detection2D()
                det.header = msg.header

                # Bounding box
                x1, y1, x2, y2 = box.xyxy[0].cpu().numpy()
                det.bbox.center.position.x = float((x1 + x2) / 2)
                det.bbox.center.position.y = float((y1 + y2) / 2)
                det.bbox.size_x = float(x2 - x1)
                det.bbox.size_y = float(y2 - y1)

                # Classification
                hyp = ObjectHypothesisWithPose()
                hyp.hypothesis.class_id = str(int(box.cls[0]))
                hyp.hypothesis.score = float(box.conf[0])
                det.results.append(hyp)

                det_array.detections.append(det)

        self.pub.publish(det_array)
```

Best effort is not always the better choice: over a network, one lost fragment is enough
to lose a whole raw image. There, use a compressed transport, or make both the camera
and the subscription reliable.

### Performance tips for ML inference

- Run inference on a separate thread or process (don't block executor)
- Use GPU inference (CUDA, TensorRT) for real-time requirements
- Use `image_transport` with a compressed transport (plugin on both sides, Section 1) to reduce bandwidth to inference node
- Consider running the model as a service (request/response) for non-real-time use cases
- Pre-warm the model in `on_configure` to avoid first-inference latency

### Isaac ROS for GPU-accelerated perception (Jetson)

NVIDIA Isaac ROS provides GPU-accelerated perception packages for Jetson platforms.
Names below follow the Isaac ROS 5.0 package list; package names change between
releases, so check the list for the release you install:

- `isaac_ros_cuvslam`: GPU-accelerated visual SLAM (Visual SLAM repository)
- Object detection repository: DNN detectors such as `isaac_ros_rtdetr`, `isaac_ros_yolov8`, `isaac_ros_detectnet`
- `isaac_ros_apriltag`: GPU-accelerated AprilTag detection

Isaac ROS 4.x and earlier pass GPU data between these nodes with NITROS. Isaac ROS
5.0 (ROS 2 Lyrical) removed the NITROS packages and moved the accelerated path to
Lyrical's `rosidl::Buffer` with a CUDA buffer backend; only
`isaac_ros_nitros_bridge_ros2` remains, deprecated. Do not start new code on NITROS
APIs — see `references/communication.md` §6 for `rosidl::Buffer`, subscriber opt-in,
and how to verify the transfer path. Install via Isaac ROS apt repository, not standard ROS 2 repos.

## 9. Common failures and fixes

| Symptom | Cause | Fix |
|---|---|---|
| Image appears blue/red swapped | BGR vs RGB encoding mismatch | Check source encoding; use `bgr8` for OpenCV, `rgb8` for some cameras |
| Point cloud is empty | Depth camera not producing data or wrong topic | Check `ros2 topic echo` on depth topic, verify camera is running |
| `cv_bridge` conversion error | Encoding mismatch between source and requested | Use `toCvCopy(msg, "")` with empty encoding to keep original format |
| Synchronized callback never fires | Timestamps too far apart between sensors | Verify both topics arrive and timestamps share a compatible clock/domain and offset; then tune `ApproximateTime` queue/slop within the latency budget |
| Depth values are all 0 or NaN | Camera too close/far, IR interference | Adjust min/max depth, check for reflective surfaces |
| Camera image is dark/overexposed | Auto-exposure not configured | Set camera exposure params via ROS parameters or vendor tools |
| PCL processing is too slow | Too many points, no downsampling | Apply `VoxelGrid` filter first, reduce point cloud resolution |
| TF error when transforming detections | Camera optical frame not in TF tree | Add optical frame joint to URDF (rotation from camera_link) |

---

**See also:** `references/communication.md` for image_transport and QoS profiles for sensor data, `references/simulation.md` for simulated sensors and camera testing, `references/tf2-urdf.md` for camera optical frame conventions in URDF.
