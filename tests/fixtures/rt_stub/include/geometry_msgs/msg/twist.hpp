#pragma once
namespace geometry_msgs
{
namespace msg
{
struct Vector3
{
  double x = 0.0, y = 0.0, z = 0.0;
};
struct Twist
{
  Vector3 linear;
  Vector3 angular;
};
}  // namespace msg
}  // namespace geometry_msgs
