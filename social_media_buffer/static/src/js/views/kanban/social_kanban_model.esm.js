import {SocialKanbanModel} from "@social_media_base/views/kanban/social_kanban_model.esm";

const accountFields = SocialKanbanModel.prototype._accountFields;

SocialKanbanModel.prototype._accountFields = function () {
    return [...accountFields.call(this), "buffer_service"];
};
