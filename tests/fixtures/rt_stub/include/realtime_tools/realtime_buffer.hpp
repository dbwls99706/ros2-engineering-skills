// Signatures transplanted from realtime_tools realtime_buffer.hpp: 2.15.2, 3.15.0
// and 4.12.0 (readFromRT() L100 with try_to_lock L103, writeFromNonRT() L127).
// 5.6.1 marks the class [[deprecated]] (L54) and the header emits #warning (L46);
// with RT_STUB_MAJOR=5 this stub does the same.
#pragma once

#if RT_STUB_MAJOR >= 5
#warning This header is obsolete, please refer to the guidelines for replacement options
#define RT_STUB_DEPRECATED_BUFFER [[deprecated("refer to the guidelines for replacement options")]]
#else
#define RT_STUB_DEPRECATED_BUFFER
#endif

namespace realtime_tools
{
template <class T>
class RT_STUB_DEPRECATED_BUFFER RealtimeBuffer
{
public:
  T * readFromRT() { return &value_; }
  void writeFromNonRT(const T & data) { value_ = data; }

private:
  T value_{};
};
}  // namespace realtime_tools
