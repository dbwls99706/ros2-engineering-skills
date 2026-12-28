// Stand-in for the generated header of the MoveToPosition.action that
// references/communication.md defines: Goal {Point target_position; float64
// max_velocity}, Result {bool success; float64 total_distance; float64
// total_time}, Feedback {float64 progress; Point current_position}.
#pragma once

#include <memory>

namespace my_robot_interfaces
{
namespace action
{
struct MoveToPosition
{
  struct Point
  {
    double x{0.0};
    double y{0.0};
    double z{0.0};
  };
  struct Goal
  {
    Point target_position;
    double max_velocity{0.0};
  };
  struct Result
  {
    using SharedPtr = std::shared_ptr<Result>;
    bool success{false};
    double total_distance{0.0};
    double total_time{0.0};
  };
  struct Feedback
  {
    using SharedPtr = std::shared_ptr<Feedback>;
    double progress{0.0};
    Point current_position;
  };
};
}  // namespace action
}  // namespace my_robot_interfaces
