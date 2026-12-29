using System.Windows;
using System.Windows.Controls;
using System.Windows.Media;

namespace Papercheck;

internal sealed class ExitPrompt : Window
{
    internal enum Choice { Stay, Minimize, Pause, Quit }
    private Choice _choice;
    private readonly WrapPanel _buttons = new() { HorizontalAlignment = HorizontalAlignment.Right };

    private ExitPrompt(Window owner, string title, string text)
    {
        Owner = owner;
        Title = "文档自查";
        Width = Math.Min(500, SystemParameters.WorkArea.Width);
        SizeToContent = SizeToContent.Height;
        ShowInTaskbar = false;
        WindowStartupLocation = WindowStartupLocation.CenterOwner;
        ResizeMode = ResizeMode.NoResize;
        Background = Brushes.White;
        var content = new StackPanel { Margin = new Thickness(24, 20, 24, 22) };
        content.Children.Add(new TextBlock
        {
            Text = title, TextWrapping = TextWrapping.Wrap, FontSize = 18, FontWeight = FontWeights.SemiBold
        });
        content.Children.Add(new TextBlock
        {
            Text = text, TextWrapping = TextWrapping.Wrap, FontSize = 14, LineHeight = 23,
            Margin = new Thickness(0, 10, 0, 20)
        });
        content.Children.Add(_buttons);
        Content = content;
    }

    private void Add(string label, Choice choice)
    {
        var button = new Button
        {
            Content = label, MinWidth = 80, Padding = new Thickness(12, 7, 12, 7), FontSize = 14,
            Margin = new Thickness(8, 4, 0, 0), IsCancel = choice == Choice.Stay,
            IsDefault = choice == Choice.Stay
        };
        button.Click += (_, _) => { _choice = choice; Close(); };
        _buttons.Children.Add(button);
    }

    public static Choice Choose(Window owner, ExitState state, bool explicitQuit)
    {
        var prompt = new ExitPrompt(owner, "任务仍在进行", state.Explanation +
            (explicitQuit ? "直接退出会中断正在进行的工作。" : "最小化后可继续工作，请让电脑保持唤醒并保持应用运行。"));
        if (!explicitQuit) prompt.Add("最小化并继续", Choice.Minimize);
        if (state.Current is not null) prompt.Add("暂停后退出", Choice.Pause);
        if (explicitQuit) prompt.Add("直接退出", Choice.Quit);
        prompt.Add(state.Current is not null ? "取消" : "继续等待", Choice.Stay);
        prompt.ShowDialog();
        return prompt._choice;
    }

    public static bool WaitForSave(Window owner, ReviewExit flow, Job job, CancellationToken lifetime)
    {
        using var stop = CancellationTokenSource.CreateLinkedTokenSource(lifetime);
        var prompt = new ExitPrompt(owner, "正在暂停，等待保存进度",
            "已发出的检查结束后会保存进度并退出。选择留在应用后，已提交的暂停请求仍会生效。");
        prompt.Add("留在应用", Choice.Stay);
        bool? saved = null;
        prompt.Loaded += async (_, _) =>
        {
            try { saved = await flow.PauseAndWaitAsync(job, stop.Token); }
            catch (Exception) { saved = false; }
            if (!stop.IsCancellationRequested) prompt.Close();
        };
        prompt.ShowDialog();
        stop.Cancel();
        if (saved == false) throw new InvalidOperationException();
        return saved == true && !lifetime.IsCancellationRequested;
    }
}
