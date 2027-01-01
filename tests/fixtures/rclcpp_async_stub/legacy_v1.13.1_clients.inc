// The client examples of references/communication.md as of v1.13.1, unchanged and put
// into two functions of a node. They show what the current examples correct.
class LegacyNode : public rclcpp::Node
{
public:
  LegacyNode()
  : Node("legacy") {}

  void request_mode()
  {
    auto client = create_client<SetMode>("set_mode");

    // Wait for service with timeout
    if (!client->wait_for_service(std::chrono::seconds(5))) {
      RCLCPP_ERROR(get_logger(), "Service not available");
      return;
    }

    auto request = std::make_shared<SetMode::Request>();
    request->mode = "active";

    auto future = client->async_send_request(request,
      [this](rclcpp::Client<SetMode>::SharedFuture result) {
        auto response = result.get();
        RCLCPP_INFO(get_logger(), "Result: %s", response->message.c_str());
      });
  }

  void send_goal()
  {
    auto client = rclcpp_action::create_client<MoveToPosition>(this, "move_to_position");

    auto goal = MoveToPosition::Goal();
    goal.target_position.x = 1.0;

    auto send_goal_options = rclcpp_action::Client<MoveToPosition>::SendGoalOptions();
    send_goal_options.feedback_callback =
      [this](auto, const auto & feedback) {
        RCLCPP_INFO(get_logger(), "Progress: %.1f%%", feedback->progress);
      };
    send_goal_options.result_callback =
      [this](const auto & result) {
        switch (result.code) {
          case rclcpp_action::ResultCode::SUCCEEDED:
            RCLCPP_INFO(get_logger(), "Reached target");
            break;
          case rclcpp_action::ResultCode::ABORTED:
            RCLCPP_ERROR(get_logger(), "Goal aborted");
            break;
          case rclcpp_action::ResultCode::CANCELED:
            RCLCPP_WARN(get_logger(), "Goal canceled");
            break;
          default:
            RCLCPP_ERROR(get_logger(), "Unknown result code");
            break;
        }
      };

    client->async_send_goal(goal, send_goal_options);
    if (keep) {
      kept_client = client;
    }
  }

  bool keep{false};  // only to look at the callbacks themselves
  rclcpp_action::Client<MoveToPosition>::SharedPtr kept_client;
};
