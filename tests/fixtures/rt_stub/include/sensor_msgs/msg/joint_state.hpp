#pragma once
#include <string>
#include <vector>
#include "rclcpp/rclcpp.hpp"
namespace sensor_msgs
{
namespace msg
{
struct JointState
{
  struct Header
  {
    rclcpp::Time stamp;
    std::string frame_id;
  } header;
  std::vector<std::string> name;
  std::vector<double> position;
  std::vector<double> velocity;
  std::vector<double> effort;
};
}  // namespace msg
}  // namespace sensor_msgs
