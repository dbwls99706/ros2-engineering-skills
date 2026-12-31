// Stand-in for sensor_msgs/msg/JointState, only the fields a controller reads.
#pragma once

#include <memory>
#include <vector>

namespace sensor_msgs
{
namespace msg
{
struct JointState
{
  using ConstSharedPtr = std::shared_ptr<const JointState>;
  std::vector<double> position, velocity, effort;
};
}  // namespace msg
}  // namespace sensor_msgs
