#pragma once
#include <memory>
namespace std_msgs { namespace msg {
struct Empty { using ConstSharedPtr = std::shared_ptr<const Empty>; };
} }
