// Signatures transplanted from realtime_tools realtime_publisher.hpp.
// Select the release with -DRT_STUB_MAJOR=2|3|4|5:
//   2 = 2.15.2 (Humble): public msg_ (L66), publisher constructor (L77), trylock()
//       (L138), tryPublish (L156), unlockAndPublish() (L174).
//   3 = 3.15.0 (Jazzy): as 2.x plus the node constructor (L81-89) and try_publish()
//       (L178); tryPublish deprecated (L204-207).
//   4 = 4.12.0 (Kilted): msg_ (L67-69), trylock() (L159-162), tryPublish (L224-227)
//       and unlockAndPublish() (L239-242) deprecated.
//   5 = 5.6.1 (Lyrical/Rolling): node constructor (L79-88), publisher constructor
//       deprecated (L99-100), try_publish() copies the message (L155-167, msg_ = msg
//       at L161), msg_ private (L270); no trylock()/unlockAndPublish().
#pragma once

#include <memory>
#include <string>

#include "rclcpp/rclcpp.hpp"

#ifndef RT_STUB_MAJOR
#error "define RT_STUB_MAJOR=2|3|4|5"
#endif

#if RT_STUB_MAJOR == 4
#define RT_STUB_DEPRECATED_OLD_API [[deprecated("use try_publish()")]]
#else
#define RT_STUB_DEPRECATED_OLD_API
#endif

// 4.12.0 silences its own uses of the deprecated members (L76, L197, L246).
#pragma GCC diagnostic push
#pragma GCC diagnostic ignored "-Wdeprecated-declarations"
namespace realtime_tools
{
template <class MessageT>
class RealtimePublisher
{
public:
  using PublisherSharedPtr = typename rclcpp::Publisher<MessageT>::SharedPtr;

#if RT_STUB_MAJOR >= 3
  template <typename NodeT>
  explicit RealtimePublisher(NodeT && node, const std::string & topic_name, const rclcpp::QoS & qos)
  {
    (void)node;
    (void)topic_name;
    (void)qos;
  }

  bool try_publish(const MessageT & msg)
  {
    stored_ = msg;
    return true;
  }
#endif

#if RT_STUB_MAJOR >= 5
  [[deprecated("Use the constructor that creates the publisher internally instead.")]]
#endif
  explicit RealtimePublisher(PublisherSharedPtr publisher) : publisher_(publisher) {}

#if RT_STUB_MAJOR <= 4
  RT_STUB_DEPRECATED_OLD_API MessageT msg_;
  RT_STUB_DEPRECATED_OLD_API bool trylock() { return true; }
  RT_STUB_DEPRECATED_OLD_API void unlockAndPublish() {}
#endif

private:
  PublisherSharedPtr publisher_;
  MessageT stored_;
#if RT_STUB_MAJOR >= 5
  MessageT msg_;
#endif
};
}  // namespace realtime_tools
#pragma GCC diagnostic pop
