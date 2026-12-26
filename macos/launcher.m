#import <AppKit/AppKit.h>
#include <unistd.h>

int main(void) {
    @autoreleasepool {
        NSURL *root = [NSBundle.mainBundle.bundleURL URLByDeletingLastPathComponent];
        NSURL *script = [root URLByAppendingPathComponent:@"启动语音版.command"];
        NSURL *python = [root URLByAppendingPathComponent:@".venv/bin/python"];
        if (access(script.fileSystemRepresentation, R_OK) == 0 &&
            access(python.fileSystemRepresentation, X_OK) == 0) {
            execl("/bin/bash", "bash", script.fileSystemRepresentation, (char *)NULL);
        }

        [NSApplication sharedApplication];
        [NSApp setActivationPolicy:NSApplicationActivationPolicyRegular];
        [NSApp activate];
        NSAlert *alert = [[NSAlert alloc] init];
        alert.messageText = @"无法启动微信聊天导出（语音版）";
        alert.informativeText = @"请把应用保留在项目目录内，并按照 README.md 完成安装。";
        [alert runModal];
        return 1;
    }
}
