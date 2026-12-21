#pragma once
#include <memory>
namespace std_msgs { namespace msg {
struct Bool { bool data{false}; using ConstSharedPtr = std::shared_ptr<const Bool>; };
} }
