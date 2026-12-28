// The action server example of references/communication.md as it was at
// 94ff52c ("### Server (C++)"), placed in a class with the member and
// destructor the example described in its comments. Kept as a fixed fixture
// so tests/test_action_reference_runtime.py can show the defects the current
// example fixes; it is not extracted from the references.
class LegacyMoveToPositionServer : public rclcpp::Node
{
public:
  LegacyMoveToPositionServer()
  : Node("legacy_move_to_position_server")
  {
    server_ = rclcpp_action::create_server<MoveToPosition>(
      this, "move_to_position",
      // Goal callback — accept or reject
      [this](const rclcpp_action::GoalUUID &, std::shared_ptr<const MoveToPosition::Goal> goal)
      {
        if (goal->target_position.z < 0) {
          return rclcpp_action::GoalResponse::REJECT;
        }
        return rclcpp_action::GoalResponse::ACCEPT_AND_EXECUTE;
      },
      // Cancel callback
      [this](const std::shared_ptr<GoalHandle>)
      {
        return rclcpp_action::CancelResponse::ACCEPT;
      },
      [this](const std::shared_ptr<GoalHandle> goal_handle)
      {
        // Join any previously running execution thread before starting a new one
        if (execution_thread_.joinable()) {
          execution_thread_.join();
        }
        execution_thread_ = std::thread{[this, goal_handle]() {
          auto feedback = std::make_shared<MoveToPosition::Feedback>();
          auto result = std::make_shared<MoveToPosition::Result>();

          try {
            while (rclcpp::ok() && !at_target()) {
              if (goal_handle->is_canceling()) {
                result->success = false;
                goal_handle->canceled(result);
                return;
              }
              feedback->progress = compute_progress();
              goal_handle->publish_feedback(feedback);
              std::this_thread::sleep_for(std::chrono::milliseconds(100));
            }
            result->success = true;
            goal_handle->succeed(result);
          } catch (const std::exception & e) {
            RCLCPP_ERROR(get_logger(), "Action execution failed: %s", e.what());
            result->success = false;
            goal_handle->abort(result);
          }
        }};
      });
  }

  ~LegacyMoveToPositionServer() override
  {
    if (execution_thread_.joinable()) {
      execution_thread_.join();
    }
  }

  bool at_target();
  double compute_progress();

  rclcpp_action::Server<MoveToPosition>::SharedPtr server_;
  std::thread execution_thread_;
};
