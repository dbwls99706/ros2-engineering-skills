// Stand-in for the generated header of the SetMode.srv that
// references/communication.md defines.
#pragma once

#include <memory>
#include <string>

namespace my_robot_interfaces
{
namespace srv
{
struct SetMode
{
  struct Request
  {
    std::string mode;
    bool force{false};
  };
  struct Response
  {
    bool success{false};
    std::string message;
  };
};
}  // namespace srv
}  // namespace my_robot_interfaces
